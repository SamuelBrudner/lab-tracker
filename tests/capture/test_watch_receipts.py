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
