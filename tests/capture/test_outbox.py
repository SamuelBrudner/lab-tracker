"""Tests for the shared outbox drain mechanics (lab-tracker-ggzs.1).

These cover the semantics all three adapters (watch/repo/hpc) now share: a
malformed record is quarantined without aborting the batch, actionable records
are selected before the limit is spent (so a terminal-first record cannot starve
pending work), and concurrent drainers are serialized by an advisory lock.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lab_tracker_client import hpc, repo, watch
from lab_tracker_client import outbox as _outbox


def _write(outbox: Path, name: str, payload: object) -> Path:
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / name
    path.write_text(json.dumps(payload) if not isinstance(payload, str) else payload)
    return path


def _read_event(path: Path) -> dict:
    data = json.loads(path.read_text())  # raises on malformed -> quarantined
    if not isinstance(data, dict):
        raise ValueError("event must be an object")
    return data


def _is_actionable(event: dict) -> bool:
    return event.get("status") != "synced"


def _make_drain(
    outbox: Path,
    processed: list[str],
    *,
    limit: int | None = None,
    during_upload: Callable[[], None] | None = None,
) -> dict:
    def process(path: Path, event: dict) -> dict:
        processed.append(event["id"])
        if during_upload:
            during_upload()
        _outbox.write_json_atomic(path, {**event, "status": "synced"})
        return {"action": "synced", "path": str(path), "id": event["id"]}

    def on_skipped(path: Path, event: dict) -> dict:
        return {
            "action": "skipped",
            "path": str(path),
            "id": event["id"],
            "reason": "already_synced",
        }

    def on_failure(path: Path, event: dict, exc: Exception) -> dict:
        return {"action": "failed", "path": str(path), "id": event["id"], "error": str(exc)}

    return _outbox.drain_outbox(
        outbox=outbox,
        command="test-sync",
        dry_run=False,
        request_draft=False,
        limit=limit,
        read_event=_read_event,
        is_actionable=_is_actionable,
        process=process,
        on_skipped=on_skipped,
        on_failure=on_failure,
    )


@pytest.mark.parametrize("adapter", [repo, hpc, watch])
def test_dry_run_leaves_unreadable_events_and_absent_outboxes_alone(
    tmp_path: Path, adapter
) -> None:
    outbox = tmp_path / "outbox"
    options = {"default_project_id": "example"} if adapter is watch else {}
    adapter.sync_outbox_path(None, outbox, dry_run=True, **options)
    assert not outbox.exists()

    path = _write(outbox, "broken.json", "{invalid")
    result = adapter.sync_outbox_path(None, outbox, dry_run=True, **options)
    assert result["errors"][0]["reason"] == "unreadable_event"
    assert result["errors"][0]["action"] == "skipped"
    assert not result.get("quarantined")
    assert list(outbox.iterdir()) == [path]
    assert path.read_text() == "{invalid"


def test_malformed_record_is_quarantined_and_batch_continues(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    _write(outbox, "a.json", "{not valid json")
    _write(outbox, "b.json", {"id": "b", "status": "pending"})

    processed: list[str] = []
    summary = _make_drain(outbox, processed)

    # The valid sibling still drained.
    assert processed == ["b"]
    # The poison record was quarantined out of the *.json drain set, durably.
    assert not (outbox / "a.json").exists()
    assert (outbox / "a.json.quarantine").exists()
    error_sidecar = json.loads((outbox / "a.json.error").read_text())
    assert error_sidecar["original_path"].endswith("a.json")
    assert error_sidecar["error"]
    assert summary["quarantined"] == 1
    actions = {r["action"] for r in summary["results"]}
    assert actions == {"quarantined", "synced"}
    assert any(e["action"] == "quarantined" for e in summary["errors"])
    # The quarantined file is never re-picked; only the valid sibling remains.
    assert [p.name for p in _outbox.list_event_files(outbox)] == ["b.json"]
    assert _outbox.count_quarantined(outbox) == 1


def test_terminal_first_with_limit_one_still_reaches_pending(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    # 'a' sorts before 'b'; 'a' is already synced (terminal), 'b' is pending.
    _write(outbox, "a.json", {"id": "a", "status": "synced"})
    _write(outbox, "b.json", {"id": "b", "status": "pending"})

    processed: list[str] = []
    summary = _make_drain(outbox, processed, limit=1)

    # The terminal record does not consume the limit budget, so pending work runs.
    assert processed == ["b"]
    assert summary["processed"] == 2  # one skipped + one synced
    by_id = {r["id"]: r["action"] for r in summary["results"]}
    assert by_id == {"a": "skipped", "b": "synced"}


def test_limit_bounds_actionable_records_not_files(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    _write(outbox, "a.json", {"id": "a", "status": "pending"})
    _write(outbox, "b.json", {"id": "b", "status": "synced"})
    _write(outbox, "c.json", {"id": "c", "status": "pending"})
    _write(outbox, "d.json", {"id": "d", "status": "pending"})

    processed: list[str] = []
    summary = _make_drain(outbox, processed, limit=2)

    # 'b' (terminal) is skipped for free; the limit bounds the two actionable
    # records actually processed. 'd' is left for a later run.
    assert processed == ["a", "c"]
    assert "d" not in {r["id"] for r in summary["results"]}


def test_process_failure_is_recorded_and_batch_continues(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    _write(outbox, "a.json", {"id": "a", "status": "pending"})
    _write(outbox, "b.json", {"id": "b", "status": "pending"})

    def read_event(path: Path) -> dict:
        return _read_event(path)

    def process(path: Path, event: dict) -> dict:
        if event["id"] == "a":
            raise RuntimeError("boom")
        return {"action": "synced", "path": str(path), "id": event["id"]}

    summary = _outbox.drain_outbox(
        outbox=outbox,
        command="test-sync",
        dry_run=False,
        request_draft=False,
        limit=None,
        read_event=read_event,
        is_actionable=_is_actionable,
        process=process,
        on_skipped=lambda p, e: {"action": "skipped", "id": e["id"]},
        on_failure=lambda p, e, exc: {"action": "failed", "id": e["id"], "error": str(exc)},
    )

    by_id = {r["id"]: r["action"] for r in summary["results"]}
    assert by_id == {"a": "failed", "b": "synced"}
    assert any(e["action"] == "failed" for e in summary["errors"])


def test_overlapping_syncs_upload_the_pending_event_only_once(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    _write(outbox, "a.json", {"id": "a", "status": "pending"})
    processed: list[str] = []
    competing: list[dict] = []

    def sync_again():
        competing.append(_make_drain(outbox, processed))

    first = _make_drain(outbox, processed, during_upload=sync_again)
    assert first["errors"] == []
    assert processed == ["a"]
    [summary] = competing
    assert summary["locked"] is True
    assert summary["results"] == []

    # Once released, a fresh drain delivers only the new event.
    _write(outbox, "b.json", {"id": "b", "status": "pending"})
    processed_after: list[str] = []
    summary_after = _make_drain(outbox, processed_after)
    assert processed_after == ["b"]
    assert "locked" not in summary_after


@pytest.mark.parametrize("destinations", [1, 4])
def test_concurrent_writes_publish_complete_events(tmp_path: Path, destinations: int) -> None:
    paths = [tmp_path / f"event-{n}.json" for n in range(destinations)]
    records = [{"writer": n, "data": str(n) * 500_000} for n in range(4)]
    start = threading.Barrier(len(records), timeout=10)

    def write(record):
        start.wait()
        _outbox.write_json_atomic(paths[record["writer"] % destinations], record)

    with ThreadPoolExecutor(max_workers=len(records)) as pool:
        # Propagate failures from every writer, even if another one succeeded.
        list(pool.map(write, records))

    assert set(tmp_path.iterdir()) == set(paths)
    for index, path in enumerate(paths):
        assert json.loads(path.read_bytes()) in records[index::destinations]


def test_blocked_event_write_leaves_no_partial_capture_and_can_be_retried(tmp_path):
    event = tmp_path / "event.json"
    event.mkdir()
    record = {"id": "a", "status": "pending"}

    with pytest.raises(OSError):
        _outbox.write_json_atomic(event, record)
    assert list(tmp_path.iterdir()) == [event]
    event.rmdir()

    _outbox.write_json_atomic(event, record)
    assert _read_event(event) == record


# --- skipped-commit log -------------------------------------------------------


def test_skipped_commit_log_is_appended_counted_and_never_drained(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    first = _outbox.record_skipped_commit(
        outbox, {"adapter": "lt-repo", "git_commit": "a" * 40, "reason": "merge_commit"}
    )
    _outbox.record_skipped_commit(
        outbox, {"adapter": "lt-repo", "git_commit": "b" * 40, "reason": "fixup_subject"}
    )

    assert first == outbox / _outbox.SKIPPED_LOG_FILENAME
    assert _outbox.count_skipped_commits(outbox) == 2
    assert [item["reason"] for item in _outbox.list_skipped_commits(outbox)] == [
        "merge_commit",
        "fixup_subject",
    ]
    # The log sits outside the *.json drain set: never an event, never drained.
    assert _outbox.list_event_files(outbox) == []
    processed: list[str] = []
    summary = _make_drain(outbox, processed)
    assert processed == []
    assert summary["processed"] == 0
    assert _outbox.count_skipped_commits(outbox) == 2


def test_count_skipped_commits_is_zero_without_log(tmp_path: Path) -> None:
    assert _outbox.count_skipped_commits(tmp_path / "missing") == 0
    assert _outbox.list_skipped_commits(tmp_path / "missing") == []
    assert not (tmp_path / "missing").exists()


def test_list_skipped_commits_names_a_malformed_line(tmp_path: Path) -> None:
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    (outbox / _outbox.SKIPPED_LOG_FILENAME).write_text('{"reason": "x"}\nnot json\n')

    assert _outbox.count_skipped_commits(outbox) == 2
    with pytest.raises(ValueError, match=":2:"):
        _outbox.list_skipped_commits(outbox)
