"""A watched file is delivered only when the reply identifies its saved record."""

import hashlib

import httpx
import pytest

from lab_tracker_client import watch
from tests.support.capture import download_note, in_process_tracker


@pytest.fixture
def watched_file(tmp_path, monkeypatch, client, admin_auth_headers):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LAB_TRACKER_WATCH_CONFIG", raising=False)
    monkeypatch.delenv("LAB_TRACKER_WATCH_OUTBOX", raising=False)
    with in_process_tracker(client, admin_auth_headers) as tracker:
        project_id = tracker.get_or_create_project(name="Instrument runs").id
    config = watch.init_config(project_id=project_id)
    folder = tmp_path / "input"
    folder.mkdir()
    payload = b"temperature,18\n"
    (folder / "run.csv").write_bytes(payload)

    return config, folder, payload


@pytest.fixture
def sync(client, admin_auth_headers):
    """Simulate a damaged success response after the server committed the write."""

    def attempt(config, *, damage=None):
        def serve(request):
            response = client._transport.handle_request(request)
            if damage and request.method == "POST" and response.status_code == 201:
                response.read()
                data = response.json()["data"]
                data.update(damage)
                return httpx.Response(201, json={"data": data})
            return response

        with in_process_tracker(
            client, admin_auth_headers, transport=httpx.MockTransport(serve)
        ) as tracker:
            result = watch.sync_outbox(tracker, config)
        status = watch.outbox_status(config.outbox_path())
        [event] = status["events"]
        if damage:
            assert result["errors"]
            assert status["failed"] == 1 and status["synced"] == 0
        else:
            assert not result["errors"]
            assert status["synced"] == 1 and status["failed"] == 0
        return event

    return attempt


@pytest.mark.parametrize(
    "damage",
    [
        {"note_id": None},
        {"project_id": "another-project"},
        {"metadata": {"evidence_content_hash": "a" * 64}},
        {"metadata": {"evidence_source_external_id": "other-file.csv"}},
    ],
    ids=["missing-id", "wrong-project", "wrong-contents", "wrong-file"],
)
def test_file_retry_finds_the_saved_note_and_its_original_bytes(
    watched_file, sync, client, admin_auth_headers, damage
):
    config, folder, payload = watched_file
    assert not watch.scan_watch(config, mode="files", root=folder)["errors"]
    assert sync(config, damage=damage)["note_id"] is None
    confirmed = sync(config)
    with in_process_tracker(client, admin_auth_headers) as tracker:
        [note] = tracker.list_notes(project_id=config.project_id)
    assert confirmed["note_id"] == note["note_id"]
    assert download_note(client, admin_auth_headers, note) == payload


@pytest.mark.parametrize(
    "damage",
    [
        {"output_id": None},
        {"session_id": "another-session"},
        {"file_path": "other-file.csv"},
        {"checksum": "a" * 64},
        {"size_bytes": 999},
    ],
    ids=["missing-id", "wrong-session", "wrong-path", "wrong-checksum", "wrong-size"],
)
def test_output_retry_recovers_the_same_registration_for_the_scanned_session(
    watched_file, sync, client, admin_auth_headers, damage
):
    config, folder, payload = watched_file
    session = client.post(
        "/sessions",
        headers=admin_auth_headers,
        json={"project_id": config.project_id, "session_type": "operational"},
    ).json()["data"]["session_id"]
    assert not watch.scan_watch(
        config, mode="files", root=folder, sink=watch.SINK_ACQUISITION_OUTPUT, session_id=session
    )["errors"]
    endpoint = f"/sessions/{session}/outputs"
    assert sync(config, damage=damage)["output_id"] is None
    [before] = client.get(endpoint, headers=admin_auth_headers).json()["data"]
    confirmed = sync(config)
    [output] = client.get(endpoint, headers=admin_auth_headers).json()["data"]
    assert confirmed["output_id"] == before["output_id"] == output["output_id"]
    assert output["file_path"] == "run.csv"
    assert output["checksum"] == hashlib.sha256(payload).hexdigest()
    assert output["size_bytes"] == len(payload)


@pytest.mark.parametrize("mode", ["files", "manifest"])
@pytest.mark.parametrize("outcome", ["interrupted", "lost-reply", "draft"])
def test_retry_after_late_binding_stays_in_the_original_project(
    tmp_path, monkeypatch, client, admin_auth_headers, mode, outcome
):
    monkeypatch.chdir(tmp_path)
    for name in ("PROJECT_ID", "WATCH_CONFIG", "WATCH_OUTBOX", "SESSION_ID"):
        monkeypatch.delenv(f"LAB_TRACKER_{name}", raising=False)
    folder = tmp_path / "inbox"
    folder.mkdir()
    if mode == "files":
        (folder / "scores.csv").write_bytes(b"score,72\n")
    else:
        (folder / "scores.json").write_text('{"summary": "score,72"}')
    config = watch.init_config()
    scan = watch.scan_watch(config, mode=mode, root=folder, pattern="*.json")
    assert not scan["errors"]
    assert scan["processed"] == 1
    outbox = config.outbox_path()
    with in_process_tracker(client, admin_auth_headers) as tracker:
        first, second = [tracker.get_or_create_project(name=name).id for name in ("A", "B")]
        # A preview can use a different default from the actual upload.
        preview = watch.sync_outbox_path(tracker, outbox, default_project_id=second, dry_run=True)
        assert not preview["errors"]
        assert tracker.list_notes(project_id=second) == []

    def lose_receipt(request):
        response = client.send(request)
        if request.url.path == "/notes/upload-file":
            response.raise_for_status()
            if outcome == "interrupted":
                raise KeyboardInterrupt
            if outcome == "lost-reply":
                raise httpx.ReadError("Lost response", request=request)
        return response

    with in_process_tracker(
        client, admin_auth_headers, project_id=first, transport=httpx.MockTransport(lose_receipt)
    ) as tracker:
        if outcome == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                watch.sync_outbox(tracker, config)
        else:
            attempt = watch.sync_outbox(tracker, config)
            assert bool(attempt["errors"]) == (outcome == "lost-reply")
        [original] = tracker.list_notes(project_id=first)

    if mode == "files" and outcome == "lost-reply":
        path = folder / "scores.csv"
        body = path.read_bytes()
        path.unlink()
        with in_process_tracker(client, admin_auth_headers, project_id=second) as tracker:
            assert watch.sync_outbox(tracker, config)["errors"]
        path.write_bytes(body)
        assert not watch.scan_watch(config, mode=mode, root=folder)["errors"]

    def recover(request):
        if request.url.path.endswith("/analysis-graph-drafts"):
            draft = {"change_set_id": "review", "project_id": first, "source_note_id": original.id}
            return httpx.Response(201, json={"data": draft})
        return client.send(request)

    with in_process_tracker(
        client, admin_auth_headers, project_id=second, transport=httpx.MockTransport(recover)
    ) as tracker:
        retry = watch.sync_outbox(tracker, config, request_draft=outcome == "draft")
        assert tracker.list_notes(project_id=second) == []
        assert not retry["errors"]
        [saved] = tracker.list_notes(project_id=first)
        assert saved.id == original.id
        assert b"score,72" in download_note(client, admin_auth_headers, saved)
        [receipt] = watch.outbox_status(outbox)["events"]
        assert receipt["project_id"] == first and receipt["note_id"] == saved.id
        if outcome == "draft":
            assert receipt["change_set_id"] == "review"
