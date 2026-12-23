"""SQLite backup and restore helpers for the local Lab Tracker runtime."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from uuid import uuid4

from sqlalchemy.dialects.sqlite import pysqlite
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from lab_tracker.process_lock import ProcessLock

DEFAULT_BACKUP_KEEP = 10


class BackupError(RuntimeError):
    """Raised when a requested backup or restore cannot be completed safely."""


class _EmptyDatabase(BackupError):
    """A new SQLite database can pass integrity_check without holding any tables."""


@dataclass(frozen=True)
class BackupResult:
    source_path: Path | None
    backup_path: Path | None
    pruned_paths: tuple[Path, ...] = ()
    skipped_reason: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "source_path": str(self.source_path) if self.source_path else None,
            "backup_path": str(self.backup_path) if self.backup_path else None,
            "pruned_paths": [str(path) for path in self.pruned_paths],
            "skipped_reason": self.skipped_reason,
        }


@dataclass(frozen=True)
class RestoreResult:
    backup_path: Path
    restored_path: Path

    def as_dict(self) -> dict[str, str]:
        return {
            "backup_path": str(self.backup_path),
            "restored_path": str(self.restored_path),
        }


def sqlite_database_path(database_url: str) -> Path | None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return None
    if not url.database or url.database == ":memory:":
        return None

    # Ask the same dialect as the app which filename the driver receives.
    # A plain path can contain literal percent signs and a literal "file:".
    try:
        args, options = pysqlite.dialect().create_connect_args(url)
    except (ArgumentError, TypeError, ValueError) as exc:
        raise BackupError("Cannot determine the SQLite file from this URL.") from exc
    filename = str(args[0])
    if options.get("uri") and filename.startswith("file:"):
        # A URL parser discards embedded newlines and tabs. Refuse such
        # names instead of choosing a different file for an offline restore.
        if any(c in filename for c in ("\n", "\r", "\t", "#")):
            raise BackupError("Encode special characters in the SQLite file URI.")
        try:
            uri = urlsplit(filename)
        except ValueError as exc:
            raise BackupError("Invalid SQLite file URI.") from exc
        if uri.netloc not in ("", "localhost") or "vfs" in url.query:
            raise BackupError("Backup and restore require a local SQLite file.")
        # SQLite recognizes the decoded memory name before any filesystem
        # lookup. Windows path conversion treats its colons as drive markers.
        if url.query.get("mode") == "memory" or unquote(uri.path) == ":memory:":
            return None
        filename = url2pathname(uri.path)
        if not filename or "\x00" in filename:
            raise BackupError("Cannot determine the local SQLite file from this URL.")
    return Path(filename).resolve()


def database_lock_path(database_url: str) -> Path | None:
    """Path of the advisory lock sidecar for a file-backed SQLite database.

    Returns ``None`` for non-SQLite or in-memory databases, which need no lock
    coordination between the server and the offline restore tool.
    """

    db_path = sqlite_database_path(database_url)
    if db_path is None:
        return None
    return _lock_path_for(db_path)


def _lock_path_for(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.name}.lock")


def _sqlite_ro_uri(path: Path, *, snapshot: bool = False) -> str:
    """Read-only SQLite ``file:`` URI for an absolute path.

    Uses ``Path.as_uri()`` so the result is a valid *absolute* URI on every
    platform (``file:///C:/...`` on Windows) and percent-encodes characters such
    as ``?`` and ``#`` that would otherwise be parsed as URI query/fragment
    delimiters and silently address the wrong (or an empty) database.
    """

    uri = f"{path.as_uri()}?mode=ro"
    # A completed single-file snapshot can retain WAL mode in its header.
    # Even mode=ro would try to create a -wal and -shm beside it. Never use
    # immutable on the live backup source or ignore an existing journal.
    if snapshot and not any(
        path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-journal")
    ):
        return uri + "&immutable=1"
    return uri


def create_sqlite_backup(
    database_url: str,
    *,
    backup_dir: str | Path,
    keep: int = DEFAULT_BACKUP_KEEP,
    skip_missing: bool = False,
    skip_unsupported: bool = False,
) -> BackupResult:
    if keep < 1:
        raise BackupError("Backup retention must keep at least one snapshot.")

    source_path = sqlite_database_path(database_url)
    if source_path is None:
        if skip_unsupported:
            return BackupResult(
                source_path=None,
                backup_path=None,
                skipped_reason="database is not file-backed SQLite",
            )
        raise BackupError("Backup supports only file-backed SQLite database URLs.")
    if not source_path.exists():
        if skip_missing:
            return BackupResult(
                source_path=source_path,
                backup_path=None,
                skipped_reason="database file does not exist yet",
            )
        raise BackupError(f"SQLite database does not exist: {source_path}")

    destination_dir = Path(backup_dir).expanduser().resolve()
    destination_dir.mkdir(parents=True, exist_ok=True)
    # The default backup directory is shared by all checkouts on this machine.
    source_key = hashlib.sha256(os.fsencode(os.path.normcase(source_path))).hexdigest()[:20]
    prefix = f"{source_path.stem}.backup-{source_key}-"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = destination_dir / f"{prefix}{timestamp}.sqlite3"
    temp_path = destination_dir / f".backup-{uuid4().hex}.tmp"
    try:
        _copy_sqlite_database(source_path, temp_path)
        _assert_sqlite_integrity(temp_path)
        temp_path.replace(backup_path)
    except _EmptyDatabase as exc:
        if not skip_missing:
            raise BackupError(f"SQLite database has no tables: {source_path}") from exc
        return BackupResult(source_path, None, skipped_reason="database has no tables yet")
    except sqlite3.DatabaseError as exc:
        raise BackupError(
            f"Could not copy {source_path}: {exc}. Check the database and backup directory "
            "before retrying. Earlier backups have been kept."
        ) from exc
    finally:
        _remove_sqlite_sidecars(temp_path)
        temp_path.unlink(missing_ok=True)
    pruned_paths = _prune_snapshots(backup_path, prefix, keep=keep)
    return BackupResult(
        source_path=source_path,
        backup_path=backup_path,
        pruned_paths=tuple(pruned_paths),
    )


def restore_sqlite_backup(
    backup_path: str | Path,
    database_url: str,
    *,
    force: bool = False,
) -> RestoreResult:
    source_path = Path(backup_path).expanduser().resolve()
    if not source_path.exists():
        raise BackupError(f"Backup does not exist: {source_path}")
    _assert_sqlite_integrity(source_path)

    target_path = sqlite_database_path(database_url)
    if target_path is None:
        raise BackupError("Restore supports only file-backed SQLite database URLs.")
    if target_path.exists() and not force:
        raise BackupError(
            f"Refusing to overwrite {target_path}. Re-run with --force after stopping Lab Tracker."
        )

    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock = ProcessLock(_lock_path_for(target_path))
    if not lock.acquire():
        raise BackupError(
            "Refusing to restore because Lab Tracker appears to be running "
            f"(could not acquire the database lock for {target_path}). "
            "Stop the server and retry."
        )
    try:
        temp_path = target_path.with_name(f".{target_path.name}.restore-{uuid4().hex}.tmp")
        try:
            _copy_sqlite_database(source_path, temp_path, snapshot=True)
            _assert_sqlite_integrity(temp_path)
            if target_path.exists():
                if not force:
                    raise BackupError(f"Refusing to overwrite {target_path}.")
                _prepare_restore_target(target_path)
            # Only SQLite can safely retire the target's recovery files. A
            # failed rename must leave every committed change readable.
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = target_path.with_name(target_path.name + suffix)
                if sidecar.exists():
                    raise BackupError(f"Refusing to restore while {sidecar} still exists.")
            temp_path.replace(target_path)
        finally:
            _remove_sqlite_sidecars(temp_path)
            temp_path.unlink(missing_ok=True)
    finally:
        lock.release()
    return RestoreResult(backup_path=source_path, restored_path=target_path)


def _copy_sqlite_database(
    source_path: Path, destination_path: Path, *, snapshot: bool = False
) -> None:
    source_uri = _sqlite_ro_uri(source_path, snapshot=snapshot)
    with (
        closing(sqlite3.connect(source_uri, uri=True)) as source,
        closing(sqlite3.connect(destination_path)) as destination,
        source,
        destination,
    ):
        source.backup(destination)


def _assert_sqlite_integrity(path: Path) -> None:
    # Open read-only: the source/backup snapshots checked here must never be
    # mutated (touched mtime, spawned -wal/-shm sidecars, or write-locked on
    # read-only media) just to verify them.
    try:
        with closing(sqlite3.connect(_sqlite_ro_uri(path, snapshot=True), uri=True)) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
            ).fetchone():
                raise _EmptyDatabase(f"SQLite snapshot has no tables: {path}")
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Could not verify SQLite snapshot {path}: {exc}") from exc
    if result is None or result[0] != "ok":
        raise BackupError(f"SQLite integrity check failed for {path}.")


def _prune_snapshots(current: Path, prefix: str, *, keep: int) -> list[Path]:
    # Legacy stem-only names cannot safely be assigned to a source. Leave them alone.
    pattern = re.compile(re.escape(prefix) + r"[0-9]{8}T[0-9]{12}Z\.sqlite3")
    snapshots = sorted(
        (
            path
            for path in current.parent.iterdir()
            if path != current and pattern.fullmatch(path.name) and path.is_file()
        ),
        reverse=True,
    )
    pruned: list[Path] = []
    for snapshot in snapshots[keep - 1 :]:
        snapshot.unlink(missing_ok=True)
        pruned.append(snapshot)
    return pruned


def _prepare_restore_target(path: Path) -> None:
    try:
        with closing(sqlite3.connect(path, timeout=0.1, isolation_level=None)) as connection:
            # BEGIN EXCLUSIVE by itself allows concurrent WAL readers. Request
            # exclusive access before the first read, then let SQLite fold any
            # outstanding commits into the original database before closing.
            connection.execute("PRAGMA locking_mode=EXCLUSIVE")
            connection.execute("BEGIN EXCLUSIVE")
            connection.execute("ROLLBACK")
            busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise BackupError(f"Refusing to restore because {path} is still in use.")
    except sqlite3.OperationalError as exc:
        raise BackupError(
            f"Refusing to restore because the target database appears to be in use: {path}"
        ) from exc
    except sqlite3.DatabaseError as exc:
        raise BackupError(
            f"Cannot safely replace {path}: {exc}. Keep the damaged database and its "
            "journal files together. Restore to a new database path with --database-url."
        ) from exc


def _remove_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(f"{path.name}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
