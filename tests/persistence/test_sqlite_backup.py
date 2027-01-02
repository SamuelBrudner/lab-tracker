from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from lab_tracker.backup import (
    BackupError,
    create_sqlite_backup,
    database_lock_path,
    restore_sqlite_backup,
    sqlite_database_path,
)
from lab_tracker.cli import main
from lab_tracker.process_lock import ProcessLock


def _sqlite_url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path}"


def _read_values(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as connection, connection:
        rows = connection.execute("SELECT value FROM example ORDER BY value").fetchall()
    return [row[0] for row in rows]


def _write_example_database(path: Path, value: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE example (value TEXT NOT NULL)")
        connection.execute("INSERT INTO example (value) VALUES (?)", (value,))


def test_sqlite_database_path_resolves_file_backed_urls(tmp_path: Path) -> None:
    db_path = tmp_path / "lab-tracker.db"

    assert sqlite_database_path(_sqlite_url(db_path)) == db_path.resolve()
    assert sqlite_database_path("sqlite+pysqlite:///:memory:") is None
    assert sqlite_database_path("postgresql+psycopg://example") is None


@pytest.mark.parametrize("read_only", [False, True])
def test_standalone_wal_backup_restores_without_writing_beside_it(tmp_path, read_only):
    db_path = tmp_path / "live.db"
    backup_dir = tmp_path / "backups"
    live_connection = sqlite3.connect(db_path)
    try:
        live_connection.execute("PRAGMA journal_mode=WAL")
        live_connection.execute("CREATE TABLE example (value TEXT NOT NULL)")
        live_connection.execute("INSERT INTO example (value) VALUES ('committed')")
        live_connection.commit()

        result = create_sqlite_backup(_sqlite_url(db_path), backup_dir=backup_dir)
    finally:
        live_connection.close()

    assert result.backup_path is not None
    snapshot = result.backup_path
    original = snapshot.read_bytes()
    target = tmp_path / "restored.db"
    if read_only:
        snapshot.chmod(0o444)
        backup_dir.chmod(0o555)
    try:
        restore_sqlite_backup(snapshot, _sqlite_url(target))
        assert _read_values(target) == ["committed"]
        assert list(backup_dir.iterdir()) == [snapshot]
        assert snapshot.read_bytes() == original
    finally:
        if read_only:
            backup_dir.chmod(0o755)
            snapshot.chmod(0o600)
    newest = create_sqlite_backup(_sqlite_url(db_path), backup_dir=backup_dir, keep=1)
    assert list(backup_dir.iterdir()) == [newest.backup_path]


def test_restore_reads_commits_in_an_existing_wal(tmp_path):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _write_example_database(source, "original")
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE example SET value = 'committed later'")
        writer.commit()
        restore_sqlite_backup(source, _sqlite_url(target))
    assert _read_values(target) == ["committed later"]


@pytest.mark.parametrize(
    "other_name",
    [
        "lab.db",
        "lab.sqlite",
        pytest.param(
            "lab*.db",
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows forbids * in filenames"),
        ),
    ],
)
def test_retention_keeps_each_sources_latest_snapshot(tmp_path: Path, other_name: str) -> None:
    destination = tmp_path / "backups"
    destination.mkdir()
    legacy = destination / "lab.backup-20260101T000000000000Z.sqlite3"
    _write_example_database(legacy, "legacy")
    first = tmp_path / ("lab1.db" if "*" in other_name else "lab.db")
    other = tmp_path / "other" / other_name
    other.parent.mkdir()
    _write_example_database(first, "first")
    _write_example_database(other, "other")
    old = create_sqlite_backup(_sqlite_url(first), backup_dir=destination, keep=1)
    second = create_sqlite_backup(_sqlite_url(other), backup_dir=destination, keep=1)
    assert old.backup_path and _read_values(old.backup_path) == ["first"]
    with closing(sqlite3.connect(first)) as db, db:
        db.execute("UPDATE example SET value = 'new'")

    latest = create_sqlite_backup(_sqlite_url(first), backup_dir=destination, keep=1)

    assert not old.backup_path.exists()
    assert second.backup_path and _read_values(second.backup_path) == ["other"]
    assert latest.backup_path and _read_values(latest.backup_path) == ["new"]
    assert _read_values(legacy) == ["legacy"]


@pytest.mark.parametrize("keep", [1, 2])
def test_overlapping_backups_leave_recoverable_snapshots(tmp_path, keep):
    source = tmp_path / "lab.db"
    folder = tmp_path / "backups"
    _write_example_database(source, "saved row")
    url = _sqlite_url(source)
    start = Barrier(4, timeout=10)

    def save():
        start.wait()
        return create_sqlite_backup(url, backup_dir=folder, keep=keep).backup_path

    with ThreadPoolExecutor(max_workers=4) as pool:
        requests = [pool.submit(save) for _ in range(4)]
        saved = {request.result() for request in requests}

    remaining = set(folder.iterdir())
    assert len(remaining) >= keep
    assert remaining <= saved
    for snapshot in remaining:
        target = tmp_path / "recovered.db"
        restore_sqlite_backup(snapshot, _sqlite_url(target), force=True)
        assert _read_values(target) == ["saved row"]

    # A later backup with no competing writers returns to the requested count.
    latest = create_sqlite_backup(url, backup_dir=folder, keep=keep).backup_path
    assert latest in set(folder.iterdir())
    assert len(list(folder.iterdir())) == keep


def test_backup_cli_keeps_the_two_most_recent_snapshots(tmp_path, capsys):
    source = tmp_path / "live.db"
    destination = tmp_path / "backups"
    _write_example_database(source, "first")
    for value in ("first", "second", "third"):
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE example SET value = ?", (value,))
        main(
            [
                "backup",
                "--database-url",
                _sqlite_url(source),
                "--to",
                str(destination),
                "--keep",
                "2",
            ]
        )
        snapshot = Path(json.loads(capsys.readouterr().out)["backup_path"])
        assert _read_values(snapshot) == [value]

    assert sorted(_read_values(path) for path in destination.iterdir()) == [["second"], ["third"]]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.parametrize("operation", ["backup", "restore", "overwrite"])
def test_private_database_stays_private_in_a_shared_folder(tmp_path, operation):
    source = tmp_path / "private.db"
    _write_example_database(source, "private row")
    source.chmod(0o600)
    target = tmp_path / "restored.db"
    if operation == "overwrite":
        _write_example_database(target, "old row")
        target.chmod(0o600)

    previous = os.umask(0o022)
    try:
        if operation == "backup":
            saved = create_sqlite_backup(_sqlite_url(source), backup_dir=tmp_path).backup_path
        else:
            saved = restore_sqlite_backup(
                source, _sqlite_url(target), force=operation == "overwrite"
            ).restored_path
    finally:
        os.umask(previous)

    assert saved is not None
    assert _read_values(saved) == ["private row"]
    assert saved.stat().st_mode & 0o077 == 0
    assert source.stat().st_mode & 0o077 == 0


@pytest.mark.slow
def test_busy_backup_exits_and_keeps_the_previous_snapshot_until_retry(tmp_path):
    source = tmp_path / "live.db"
    folder = tmp_path / "snapshots"
    _write_example_database(source, "first")
    url = _sqlite_url(source)
    previous = create_sqlite_backup(url, backup_dir=folder, keep=1).backup_path
    assert previous is not None
    command = [
        sys.executable,
        "-m",
        "lab_tracker",
        "backup",
        "--database-url",
        url,
        "--to",
        str(folder),
        "--keep",
        "1",
    ]

    with closing(sqlite3.connect(source)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE example SET value = 'second'")
        failed = subprocess.run(command, capture_output=True, text=True, timeout=20)
        assert failed.returncode == 1
        assert "locked" in failed.stderr.lower() and "retry" in failed.stderr.lower()
        assert "Traceback" not in failed.stderr
        assert list(folder.iterdir()) == [previous]
        assert _read_values(previous) == ["first"]
        writer.commit()

    retried = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
    current = Path(json.loads(retried.stdout)["backup_path"])
    assert list(folder.iterdir()) == [current]
    assert _read_values(current) == ["second"]


def test_empty_source_cannot_displace_a_good_backup(tmp_path: Path) -> None:
    source = tmp_path / "lab.db"
    _write_example_database(source, "keep this")
    destination = tmp_path / "backups"
    saved = create_sqlite_backup(_sqlite_url(source), backup_dir=destination, keep=1)
    source.write_bytes(b"")

    with pytest.raises(BackupError):
        create_sqlite_backup(_sqlite_url(source), backup_dir=destination, keep=1)

    assert saved.backup_path and _read_values(saved.backup_path) == ["keep this"]
    assert list(destination.iterdir()) == [saved.backup_path]


@pytest.mark.parametrize("contents", [b"", b"broken"])
def test_forced_restore_rejects_unusable_snapshot_and_keeps_data(tmp_path, contents):
    snapshot = tmp_path / "bad.sqlite3"
    snapshot.write_bytes(contents)
    target = tmp_path / "target.db"
    _write_example_database(target, "keep this")

    with pytest.raises(SystemExit) as error:
        main(["restore", str(snapshot), "--database-url", _sqlite_url(target), "--force"])

    assert error.value.code == 1
    assert _read_values(target) == ["keep this"]


def test_restore_refuses_existing_database_without_force(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    with pytest.raises(BackupError, match="Refusing to overwrite"):
        restore_sqlite_backup(backup_path, _sqlite_url(target_path))

    assert _read_values(target_path) == ["target"]


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_restore_refuses_an_open_reader_and_succeeds_after_close(
    tmp_path: Path, journal: str
) -> None:
    backup = tmp_path / "backup.db"
    target = tmp_path / "target.db"
    _write_example_database(backup, "backup")
    _write_example_database(target, "current")
    with closing(sqlite3.connect(target)) as reader:
        assert reader.execute(f"PRAGMA journal_mode={journal}").fetchone() == (journal,)
        reader.execute("BEGIN")
        assert reader.execute("SELECT value FROM example").fetchone() == ("current",)
        with pytest.raises(BackupError, match="in use"):
            restore_sqlite_backup(backup, _sqlite_url(target), force=True)
        assert _read_values(target) == ["current"]

    restore_sqlite_backup(backup, _sqlite_url(target), force=True)
    assert _read_values(target) == ["backup"]


@pytest.mark.parametrize("writer_open", [True, False], ids=["idle-writer", "interrupted-writer"])
def test_failed_restore_preserves_uncheckpointed_rows(tmp_path, monkeypatch, writer_open):
    backup = tmp_path / "backup.db"
    target = tmp_path / "target.db"
    current = target if writer_open else tmp_path / "original.db"
    _write_example_database(backup, "backup")
    _write_example_database(current, "current")
    replace = Path.replace

    def refuse_swap(source, destination):
        if destination == target.resolve():
            raise PermissionError("destination unavailable")
        return replace(source, destination)

    with closing(sqlite3.connect(current)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO example VALUES ('latest')")
        writer.commit()
        if not writer_open:
            # Recreate the files left by an abrupt exit, before SQLite folds
            # the last commit into the main file on a clean shutdown.
            target.write_bytes(current.read_bytes())
            target.with_suffix(".db-wal").write_bytes(current.with_suffix(".db-wal").read_bytes())
        with monkeypatch.context() as fault:
            fault.setattr(Path, "replace", refuse_swap)
            with pytest.raises(BackupError if writer_open else PermissionError):
                restore_sqlite_backup(backup, _sqlite_url(target), force=True)
        assert _read_values(target) == ["current", "latest"]
    assert _read_values(target) == ["current", "latest"]
    restore_sqlite_backup(backup, _sqlite_url(target), force=True)
    assert _read_values(target) == ["backup"]


def test_restore_refuses_locked_target_database(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    lock_connection = sqlite3.connect(target_path)
    lock_connection.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(BackupError, match="appears to be in use"):
            restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)
    finally:
        lock_connection.rollback()
        lock_connection.close()

    assert _read_values(target_path) == ["target"]


def test_restore_refuses_when_database_lock_is_held(tmp_path: Path) -> None:
    # Simulates a *running* server: it holds the advisory lock but has no active
    # SQLite transaction (an idle WAL pool connection), which the old
    # BEGIN EXCLUSIVE probe could not detect.
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    lock_path = database_lock_path(_sqlite_url(target_path))
    assert lock_path is not None
    server_lock = ProcessLock(lock_path)
    assert server_lock.acquire()
    try:
        with pytest.raises(BackupError, match="appears to be running"):
            restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)
    finally:
        server_lock.release()

    assert _read_values(target_path) == ["target"]

    # Once the "server" releases the lock, restore proceeds normally.
    result = restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)
    assert result.restored_path == target_path.resolve()
    assert _read_values(target_path) == ["backup"]


def test_database_lock_path_only_for_file_backed_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "lab.db"
    assert database_lock_path(_sqlite_url(db_path)) is not None
    assert database_lock_path("sqlite+pysqlite:///:memory:") is None
    assert database_lock_path("postgresql+psycopg://example") is None


def test_backup_does_not_create_a_missing_database(tmp_path, capsys):
    missing = tmp_path / "absent %3F #1.db"
    folder = tmp_path / "backups"

    with pytest.raises(SystemExit) as failure:
        main(["backup", "--database-url", _sqlite_url(missing), "--to", str(folder)])

    assert failure.value.code != 0
    assert missing.name in capsys.readouterr().err
    assert not missing.exists()
    assert not list(folder.glob("*"))


def test_restore_replaces_target_database_with_backup(tmp_path: Path) -> None:
    backup_path = tmp_path / "backup.sqlite3"
    target_path = tmp_path / "target.db"
    _write_example_database(backup_path, "backup")
    _write_example_database(target_path, "target")

    result = restore_sqlite_backup(backup_path, _sqlite_url(target_path), force=True)

    assert result.restored_path == target_path.resolve()
    assert _read_values(target_path) == ["backup"]


def test_backup_and_restore_cli_round_trip(tmp_path: Path, capsys) -> None:
    # A literal %3F must survive SQLite URI decoding, including on Windows.
    db_path = tmp_path / "source %3F #1.db"
    restored_path = tmp_path / "restored %3F #2.db"
    backup_dir = tmp_path / ("my backups #1" if os.name == "nt" else "my backups ? #1")
    _write_example_database(db_path, "from-cli")

    main(
        [
            "backup",
            "--database-url",
            _sqlite_url(db_path),
            "--to",
            str(backup_dir),
            "--keep",
            "1",
        ]
    )
    backup_output = json.loads(capsys.readouterr().out)

    main(
        [
            "restore",
            backup_output["backup_path"],
            "--database-url",
            _sqlite_url(restored_path),
        ]
    )
    restore_output = json.loads(capsys.readouterr().out)

    assert Path(backup_output["backup_path"]).exists()
    assert restore_output["restored_path"] == str(restored_path.resolve())
    assert _read_values(restored_path) == ["from-cli"]
    assert _read_values(db_path) == ["from-cli"]
