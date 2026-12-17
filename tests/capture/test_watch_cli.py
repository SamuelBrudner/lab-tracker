from __future__ import annotations

import json

import pytest

from lab_tracker_client import cli as lt_cli
from lab_tracker_client import watch
from tests.support.capture import cli_tracker, download_note


def _clear_watch_env(monkeypatch) -> None:
    monkeypatch.delenv("LAB_TRACKER_WATCH_CONFIG", raising=False)
    monkeypatch.delenv("LAB_TRACKER_WATCH_OUTBOX", raising=False)


def test_one_off_scan_delivers_only_included_files(
    tmp_path, watch_server, client, admin_auth_headers, capsys
) -> None:
    project = watch_server.get_or_create_project(name="One-off import").id
    config_path = tmp_path / ".lab-tracker" / "watch.json"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    selected = inbox / "capture.md"
    selected.write_bytes(b"capture text")
    (inbox / "private.csv").write_bytes(b"excluded")

    lt_cli.main(["watch", "init", "--project", project, "--config", str(config_path)])
    init_payload = json.loads(capsys.readouterr().out)
    lt_cli.main(
        [
            "watch",
            "scan",
            "--config",
            str(config_path),
            "--root",
            str(inbox),
            "--include",
            "*.md",
        ]
    )
    scan_payload = json.loads(capsys.readouterr().out)
    lt_cli.main(["watch", "status", "--config", str(config_path)])
    status_payload = json.loads(capsys.readouterr().out)

    assert init_payload["command"] == "watch-init"
    assert scan_payload["command"] == "watch-scan"
    assert scan_payload["matched"] == 1
    assert status_payload["command"] == "watch-status"
    assert status_payload["pending"] == 1

    lt_cli.main(["watch", "sync", "--config", str(config_path)])
    [note] = watch_server.list_notes(project_id=project)
    assert note["metadata"]["evidence_source_uri"] == selected.as_uri()
    assert download_note(client, admin_auth_headers, note) == selected.read_bytes()


def test_watch_cli_sync_acquisition_output(
    tmp_path, watch_server, client, admin_auth_headers, capsys
) -> None:
    project_id = watch_server.get_or_create_project(name="Outputs").id
    session = client.post(
        "/sessions",
        json={"project_id": project_id, "session_type": "operational"},
        headers=admin_auth_headers,
    ).json()["data"]["session_id"]
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    for name in ("one.bin", "two.bin"):
        (outputs / name).write_bytes(name.encode())

    watch.init_config(project_id=project_id)
    lt_cli.main(
        [
            "watch",
            "scan",
            "--root",
            str(outputs),
            "--sink",
            "acquisition-output",
            "--session",
            session,
        ]
    )
    capsys.readouterr()
    lt_cli.main(["watch", "sync", "--request-draft"])
    sync = json.loads(capsys.readouterr().out)
    assert sync["errors"] == []
    lt_cli.main(["watch", "status"])
    status = json.loads(capsys.readouterr().out)

    saved = client.get(f"/sessions/{session}/outputs", headers=admin_auth_headers).json()["data"]
    assert {row["file_path"] for row in saved} == {"one.bin", "two.bin"}
    assert all(len(row["checksum"]) == 64 and row["size_bytes"] == 7 for row in saved)
    expected = sorted(row["output_id"] for row in saved)
    assert sorted(item["output_id"] for item in sync["results"]) == expected
    assert sorted(item["output_id"] for item in status["events"]) == expected


def test_watch_status_reports_skipped_commits_and_zero_counts(
    tmp_path, monkeypatch, capsys
) -> None:
    from lab_tracker_client import outbox as _outbox

    _clear_watch_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / ".lab-tracker" / "watch.json"
    lt_cli.main(["watch", "init", "--project", "project-1", "--config", str(config_path)])
    capsys.readouterr()

    lt_cli.main(["watch", "status", "--config", str(config_path)])
    status = json.loads(capsys.readouterr().out)
    # Every count key is present on a fresh outbox, so aggregates sum uniformly.
    assert status["total"] == 0
    assert status["pending"] == 0
    assert status["failed"] == 0
    assert status["synced"] == 0
    assert status["skipped_commits"] == 0

    _outbox.record_skipped_commit(
        status["outbox"],
        {"adapter": "lt-git-snapshot", "git_commit": "a" * 40, "reason": "merge_commit"},
    )
    lt_cli.main(["watch", "status", "--config", str(config_path)])
    status = json.loads(capsys.readouterr().out)
    assert status["skipped_commits"] == 1
    assert status["total"] == 0  # the skip log is not an event


@pytest.fixture
def watch_server(tmp_path, client, admin_auth_headers, monkeypatch):
    """Point the CLI at the local test app, with all queues inside the checkout."""
    monkeypatch.chdir(tmp_path)
    for adapter in ("REPO", "WATCH", "HPC"):
        monkeypatch.delenv(f"LAB_TRACKER_{adapter}_OUTBOX", raising=False)
        monkeypatch.delenv(f"LAB_TRACKER_{adapter}_CONFIG", raising=False)

    with cli_tracker(client, admin_auth_headers, monkeypatch) as server:
        yield server


def test_limited_watch_runs_advance_and_deliver_once_per_project(tmp_path, watch_server, capsys):
    projects = [watch_server.get_or_create_project(name=name).id for name in ("First", "Second")]
    root = tmp_path / "results"
    root.mkdir()
    names = ["a.txt", "b.txt", "c.txt"]
    for name in names:
        (root / name).write_text(name)
    watch.init_config(watches=[{"project_id": pid, "root": str(root)} for pid in projects])

    for expected_count in (1, 2, 3, 4, 5, 6, 6):
        lt_cli.main(["watch", "run", "--limit", "1"])
        assert json.loads(capsys.readouterr().out)["errors"] == []
        delivered = sum(len(watch_server.list_notes(project_id=pid)) for pid in projects)
        assert delivered == expected_count

    for pid in projects:
        notes = watch_server.list_notes(project_id=pid)
        assert sorted(note["metadata"]["source_file_name"] for note in notes) == names


@pytest.mark.parametrize("command", ["scan", "run"])
def test_configured_watch_reports_bad_manifest_and_keeps_valid_sibling(
    tmp_path, watch_server, capsys, command
):
    pid = watch_server.get_or_create_project(name="Manifests").id
    root = tmp_path / "results"
    for name, text in (("bad", "{"), ("good", '{"summary":"finished"}')):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "lab-tracker-evidence.json").write_text(text)
    watch.init_config(
        project_id=pid, watches=[{"name": "jobs", "root": str(root), "mode": "manifest"}]
    )

    with pytest.raises(SystemExit) as exc:
        lt_cli.main(["watch", command])
    assert exc.value.code == 1
    [error] = json.loads(capsys.readouterr().out)["errors"]
    assert error["watch"] == "jobs"
    assert error["source"] == str(root / "bad" / "lab-tracker-evidence.json")
    assert "JSON" in error["error"]
    if command == "scan":
        lt_cli.main(["watch", "sync"])
    assert len(watch_server.list_notes(project_id=pid)) == 1


def test_limited_sync_delivers_good_manifest_and_keeps_failed_one(tmp_path, watch_server, capsys):
    project = watch_server.get_or_create_project(name="Batch").id
    root = tmp_path / "results"
    for name in ("alpha", "beta"):
        folder = root / name
        folder.mkdir(parents=True)
        manifest = {"capture_id": name, "summary": name}
        if name == "alpha":
            manifest["question_id"] = "ade082b6-c494-450c-9575-b757b4714222"
        (folder / "lab-tracker-evidence.json").write_text(json.dumps(manifest))
    watch.init_config(project_id=project)
    lt_cli.main(["watch", "scan", "--root", str(root), "--mode", "manifest"])
    capsys.readouterr()

    for _ in range(4):
        lt_cli.main(["watch", "sync", "--limit", "1", "--fail-silent"])
        capsys.readouterr()

    [note] = watch_server.list_notes(project_id=project)
    assert note["metadata"]["watch_capture_id"] == "beta"
    lt_cli.main(["watch", "status"])
    status = json.loads(capsys.readouterr().out)
    assert status["failed"] == 1
    assert status["synced"] == 1


def test_configured_scan_from_subdirectory_honors_overrides_once(
    tmp_path, watch_server, monkeypatch
):
    original = watch_server.get_or_create_project(name="Default").id
    other = watch_server.get_or_create_project(name="One scan").id
    for folder in (tmp_path / "inbox", tmp_path / "analysis" / "inbox"):
        folder.mkdir(parents=True)
        for name in ("visible.txt", "local.txt", "ignored.txt"):
            (folder / name).write_text(name)

    lt_cli.main(["watch", "add", "inbox", "--project", original, "--exclude", "ignored.txt"])
    monkeypatch.chdir(tmp_path / "analysis")
    lt_cli.main(["watch", "scan", "--project", other, "--exclude", "local.txt"])
    lt_cli.main(["watch", "sync"])
    assert not watch_server.list_notes(project_id=original)
    [sent] = watch_server.list_notes(project_id=other)
    assert sent["metadata"]["evidence_source_uri"] == (tmp_path / "inbox/visible.txt").as_uri()

    lt_cli.main(["watch", "run"])
    notes = watch_server.list_notes(project_id=original)
    assert {n["metadata"]["evidence_source_uri"] for n in notes} == {
        (tmp_path / "inbox" / name).as_uri() for name in ("visible.txt", "local.txt")
    }


@pytest.mark.parametrize("status", ["success", "committed", "archived"])
def test_manifest_status_is_workflow_metadata_only(tmp_path, watch_server, status):
    project = watch_server.get_or_create_project(name="Staging").id
    manifest = {"summary": "Done", "status": status, "payload": {"status": "committed"}}
    (tmp_path / "lab-tracker-evidence.json").write_text(json.dumps(manifest))
    lt_cli.main(["watch", "init", "--project", project])
    lt_cli.main(["watch", "scan", "--mode", "manifest", "--root", str(tmp_path)])
    lt_cli.main(["watch", "sync"])
    [note] = watch_server.list_notes(project_id=project)
    assert note["status"] == "staged"
    assert note["metadata"]["watch_manifest_status"] == status


def test_identical_manifests_in_same_named_folders_each_arrive_once(tmp_path, watch_server):
    project = watch_server.get_or_create_project(name="Separate sources").id
    expected = set()
    for group in ("first", "second"):
        folder = tmp_path / group / "run01"
        folder.mkdir(parents=True)
        path = folder / "lab-tracker-evidence.json"
        path.write_text(json.dumps({"summary": "Completed"}))
        expected.add(path.as_uri())
    lt_cli.main(["watch", "add", str(tmp_path), "--mode", "manifest", "--project", project])
    for _ in range(2):
        lt_cli.main(["watch", "run"])
    notes = watch_server.list_notes(project_id=project)
    assert len(notes) == 2
    assert {n["metadata"]["evidence_source_uri"] for n in notes} == expected


def test_zero_limit_watch_run_reports_no_deliveries_and_preserves_the_queue(
    tmp_path, watch_server, capsys
):
    project = watch_server.get_or_create_project(name="Paused").id
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "one.txt").write_text("local")
    lt_cli.main(["watch", "add", str(inbox), "--project", project])
    lt_cli.main(["watch", "scan"])
    capsys.readouterr()

    lt_cli.main(["watch", "run", "--limit", "0"])
    sync = json.loads(capsys.readouterr().out)["sync"]
    assert sync["processed"] == 0
    assert sync["results"] == sync["errors"] == []
    assert not watch_server.list_notes(project_id=project)

    lt_cli.main(["watch", "sync"])
    assert len(watch_server.list_notes(project_id=project)) == 1


@pytest.mark.parametrize("command", [("outbox", "sync"), ("watch", "run")])
@pytest.mark.parametrize("invalid", [False, True])
def test_one_limit_across_queues_including_a_failed_upload(
    tmp_path, watch_server, command, invalid
):
    project = watch_server.get_or_create_project(name="Shared budget").id
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "one.txt").write_text("local")
    flags = ["--question", "ade082b6-c494-450c-9575-b757b4714222"] if invalid else []
    lt_cli.main(["watch", "add", str(inbox), "--project", project, *flags])
    lt_cli.main(["watch", "scan"])
    lt_cli.main(["hpc", "init", "--project", project, "--cluster", "test"])
    lt_cli.main(["hpc", "begin", "--run", "example"])

    counts = []
    for _ in range(3):
        lt_cli.main([*command, "--limit", "1", "--fail-silent"])
        counts.append(len(watch_server.list_notes(project_id=project)))
    assert counts[0] <= 1
    assert counts[1:] == ([1, 1] if invalid else [2, 2])
