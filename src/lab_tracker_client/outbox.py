"""Shared, typed outbox drain mechanics for capture adapters.

The watch, repo, and HPC adapters each maintain a local outbox directory of
durable event files that later sync into Lab Tracker. They historically each
carried a near-identical drain loop that shared three latent bugs:

* the event file was decoded *before* the per-record recovery boundary, so one
  malformed/unsupported record aborted every later record in the batch;
* the oldest ``limit`` files were sliced *before* terminal states were filtered,
  so an already-synced oldest record could starve pending work forever under a
  limit; and
* one copy used a non-unique temp filename, so concurrent writers could truncate
  each other's records.

This module owns the corrected drain once. Each adapter injects its own event
codec, actionability predicate, and result/failure builders, keeping the shared
mechanism narrow (drain mechanics only) while the domain shapes stay concrete.

Key guarantees:

* Each record is decoded, classified, and processed inside a per-record
  boundary. An unreadable record is quarantined (moved out of the ``*.json``
  drain set with a durable ``.error`` sidecar) and reported, never aborting the
  batch.
* Actionable records are selected *before* ``limit`` is applied, so
  ``limit`` bounds the number of actionable records processed and terminal
  records can never consume the budget.
* Writes go through a unique-temp atomic replace, and the whole drain runs under
  a best-effort advisory lock so concurrent drainers do not double-process.

The outbox also carries a durable skip log, ``.skipped-commits.jsonl``: one JSON
line per commit a capture adapter deliberately did not record (a merge commit, a
``fixup!`` subject, an opt-in ``wip`` or ignored-path filter). The log lives
outside the ``*.json`` drain set, so it is never synced or quarantined, but every
adapter's ``outbox_status`` counts it so a skipped commit is visible rather than
silently dropped.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]

QUARANTINE_SUFFIX = ".quarantine"
ERROR_SUFFIX = ".error"
LOCK_FILENAME = ".lock"
SKIPPED_LOG_FILENAME = ".skipped-commits.jsonl"
SKIPPED_ADAPTER_KEY = "adapter"


def scoped_event_path(
    legacy: Path,
    event: Mapping[str, Any],
    identity: Callable[[Mapping[str, Any]], tuple[object, ...]],
    *,
    previous_identity: Callable[[Mapping[str, Any]], tuple[object, ...]] | None = None,
) -> Path:
    """Keep readable filenames, but distinguish destinations and unsanitized IDs.

    Reuse a pre-upgrade event only if it represents this exact capture. Renaming
    a queued event would change its source URI and could break replay.
    """
    # Leave room for the digest and the temporary suffix used by atomic writes.
    stem = legacy.stem.encode()[:180].decode(errors="ignore")

    def scoped_path(key: tuple[object, ...]) -> Path:
        digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:24]
        return legacy.with_name(f"{stem}.{digest}.json")

    key = identity(event)
    scoped = scoped_path(key)
    if scoped.exists():
        return scoped
    candidates = [legacy]
    if previous_identity:
        candidates.insert(0, scoped_path(previous_identity(event)))
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            previous = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(previous, dict) and identity(previous) == key:
                return candidate
        except (ValueError, KeyError, TypeError):
            # The normal sync path will quarantine an unreadable legacy record.
            pass
    return scoped


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write ``payload`` as JSON via a process-unique temp file.

    The temp name includes a uuid so two concurrent writers targeting the same
    event file cannot write to the same temp path and truncate each other before
    the atomic ``replace``.
    """

    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # On Windows a competing replacement can briefly hold the destination
        # open. Keep the completed file intact and retry only the rename.
        for delay in (0.01, 0.02, 0.04, 0.08, 0.16):
            try:
                tmp_path.replace(path)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
        tmp_path.replace(path)
    except OSError:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def list_event_files(outbox: str | Path) -> list[Path]:
    """Return the sorted ``*.json`` event files in ``outbox``.

    Quarantined events (``*.json.quarantine``), error sidecars, temp files, and
    the lock file all fall outside the ``*.json`` glob, so they are never
    re-drained or counted as events.
    """

    path = Path(outbox).expanduser()
    if not path.exists():
        return []
    return sorted(item for item in path.glob("*.json") if item.is_file())


def count_quarantined(outbox: str | Path) -> int:
    """Count quarantined (unreadable, moved-aside) event files in ``outbox``."""

    path = Path(outbox).expanduser()
    if not path.exists():
        return 0
    return sum(1 for item in path.glob(f"*{QUARANTINE_SUFFIX}") if item.is_file())


def skipped_log_path(outbox: str | Path) -> Path:
    """Path of the durable skip log inside ``outbox``."""

    return Path(outbox).expanduser() / SKIPPED_LOG_FILENAME


def record_skipped_commit(outbox: str | Path, record: Mapping[str, Any]) -> Path:
    """Append one skipped-commit record to ``<outbox>/.skipped-commits.jsonl``.

    The outbox directory is created when absent so the skip is durable even for
    a repository that has never queued an event. The log is append-only and
    sits outside the ``*.json`` drain set, so a skip can never be synced.
    """

    path = skipped_log_path(outbox)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(record), sort_keys=True) + "\n")
    return path


def count_skipped_commits(outbox: str | Path) -> int:
    """Number of skipped-commit records in ``outbox`` (0 when there is no log)."""

    path = skipped_log_path(outbox)
    if not path.is_file():
        return 0
    with open(path, encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


def list_skipped_commits(outbox: str | Path) -> list[JsonObject]:
    """Parsed skipped-commit records, oldest first.

    A malformed line raises ``ValueError`` naming the line; this module has no
    client dependency, so callers wrap it in their own typed error.
    """

    path = skipped_log_path(outbox)
    if not path.is_file():
        return []
    records: list[JsonObject] = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{path}:{number}: skipped-commit record is not valid JSON"
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError(f"{path}:{number}: skipped-commit record must be a JSON object")
            records.append(payload)
    return records


def quarantine_event(path: Path, error: str) -> Path:
    """Move an unreadable event out of the drain set and record why, durably.

    The poison file's bytes are preserved (renamed to ``<name>.quarantine``) and
    a companion ``<name>.error`` sidecar captures the decode error, so a
    scheduled ``--fail-silent`` run leaves an observable on-disk failure signal
    even when console output is suppressed.
    """

    quarantined = path.with_name(path.name + QUARANTINE_SUFFIX)
    with suppress(OSError):
        os.replace(path, quarantined)
    sidecar = path.with_name(path.name + ERROR_SUFFIX)
    with suppress(OSError):
        sidecar.write_text(
            json.dumps(
                {
                    "original_path": str(path),
                    "quarantined_path": str(quarantined),
                    "error": error,
                    "quarantined_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return quarantined


def _acquire_lock(handle: Any) -> bool:
    """Try to take a non-blocking exclusive lock. True if held (or unsupported)."""

    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        # Without advisory locking, unique temp files still prevent torn writes.
        return True
    except OSError:
        return False
    return True


def _release_lock(handle: Any) -> None:
    with suppress(ImportError, OSError):
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def outbox_lock(outbox: Path) -> Iterator[bool]:
    """Best-effort advisory exclusive lock over an outbox directory.

    Yields ``True`` when the lock is held (or locking is unavailable and the
    drain proceeds best-effort) and ``False`` when another drainer holds it, so
    the caller can skip rather than double-process. Never raises for
    lock-unsupported filesystems.
    """

    outbox.mkdir(parents=True, exist_ok=True)
    lock_path = outbox / LOCK_FILENAME
    try:
        handle = open(lock_path, "a+")  # noqa: SIM115 - closed in finally
    except OSError:
        # Cannot even create the lock file: proceed best-effort.
        yield True
        return
    acquired = False
    try:
        acquired = _acquire_lock(handle)
        yield acquired
    finally:
        if acquired:
            _release_lock(handle)
        handle.close()


def last_attempt_ns(outbox: Path) -> int:
    """Limited drains give the least recently attempted queue the first turn."""
    try:
        return (outbox / LOCK_FILENAME).lstat().st_mtime_ns
    except OSError:
        return 0


def drain_outbox(
    *,
    outbox: Path,
    command: str,
    dry_run: bool,
    request_draft: bool,
    limit: int | None,
    read_event: Callable[[Path], JsonObject],
    is_actionable: Callable[[JsonObject], bool],
    process: Callable[[Path, JsonObject], JsonObject],
    on_skipped: Callable[[Path, JsonObject], JsonObject],
    on_failure: Callable[[Path, JsonObject, Exception], JsonObject],
) -> JsonObject:
    """Drain an outbox with per-record recovery and select-before-limit ordering.

    Callbacks:
      * ``read_event``   decode+validate one event file (may raise on malformed).
      * ``is_actionable`` True if the event should be processed this run (i.e.
        not terminal, or terminal-but-needs-draft).
      * ``process``      sync one actionable event; return its result dict. A
        truthy ``error`` key routes the result into ``errors`` too.
      * ``on_skipped``   build the ``skipped``/``already_synced`` result dict for
        a non-actionable (terminal) event.
      * ``on_failure``   record the failure durably and build the ``failed``
        result dict when ``process`` raises.
    """

    outbox = Path(outbox).expanduser()
    results: list[JsonObject] = []
    errors: list[JsonObject] = []
    quarantined = 0
    processed_actionable = 0

    # Previews must not create the outbox, a lock file, or quarantine sidecars.
    with nullcontext(True) if dry_run else outbox_lock(outbox) as acquired:
        if not acquired:
            return drain_summary(
                command=command,
                outbox=outbox,
                dry_run=dry_run,
                request_draft=request_draft,
                results=results,
                errors=errors,
                locked=True,
            )

        def read_actionable(path: Path) -> JsonObject | None:
            nonlocal quarantined
            try:
                event = read_event(path)
            except Exception as exc:  # noqa: BLE001 - quarantine, keep draining.
                if not dry_run:
                    quarantine_event(path, str(exc))
                    quarantined += 1
                quarantine_result: JsonObject = {
                    "action": "skipped" if dry_run else "quarantined",
                    "path": str(path),
                    "reason": "unreadable_event",
                    "error": str(exc),
                }
                results.append(quarantine_result)
                errors.append(quarantine_result)
                return None
            if not is_actionable(event):
                results.append(on_skipped(path, event))
                return None
            return event

        def candidates() -> Iterator[tuple[Path, JsonObject]]:
            # A failed upload must not spend the first slot on every run.
            # Try pending uploads first, then retry failures oldest first.
            # Retain paths only, as queued payloads can be large.
            retries: list[tuple[str, Path]] = []
            for path in list_event_files(outbox):
                event = read_actionable(path)
                if event is None:
                    continue
                sync = event.get("sync") or {}
                if limit is not None and (sync.get("status") == "failed" or sync.get("last_error")):
                    last = sync.get("last_attempt_at") or sync.get("last_attempted_at")
                    if sync.get("status") == "synced":
                        last = sync.get("synced_at")  # Draft failed after a successful upload.
                    retries.append((str(last or ""), path))
                else:
                    yield path, event
            for _, path in sorted(retries):
                event = read_actionable(path)
                if event is not None:
                    yield path, event

        for path, event in candidates():
            if limit is not None and processed_actionable >= limit:
                break
            processed_actionable += 1
            try:
                result = process(path, event)
                results.append(result)
                if result.get("error"):
                    errors.append(result)
            except Exception as exc:  # noqa: BLE001 - per-record recovery boundary.
                failed = on_failure(path, event, exc)
                results.append(failed)
                errors.append(failed)

        if processed_actionable and limit is not None and not dry_run:
            # Reuse the existing lock file as a best-effort fairness hint.
            # Even an unsuccessful attempt lets another queue go first next time.
            with suppress(OSError, NotImplementedError):
                os.utime(outbox / LOCK_FILENAME, follow_symlinks=False)

    return drain_summary(
        command=command,
        outbox=outbox,
        dry_run=dry_run,
        request_draft=request_draft,
        results=results,
        errors=errors,
        quarantined=quarantined,
        attempted=processed_actionable,
    )


def drain_summary(
    *,
    command: str,
    outbox: Path,
    dry_run: bool,
    request_draft: bool,
    results: list[JsonObject],
    errors: list[JsonObject],
    quarantined: int = 0,
    locked: bool = False,
    attempted: int = 0,
) -> JsonObject:
    summary: JsonObject = {
        "command": command,
        "outbox": str(outbox),
        "dry_run": dry_run,
        "request_draft": request_draft,
        "processed": len(results),
        "attempted": attempted,
        "results": results,
        "errors": errors,
    }
    if quarantined:
        summary["quarantined"] = quarantined
    if locked:
        summary["locked"] = True
    return summary
