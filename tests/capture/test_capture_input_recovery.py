"""A rejected voice capture must leave no recording or damaged transcript behind."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def capture(client, admin_auth_headers):
    created = client.post("/projects", headers=admin_auth_headers, json={"name": "Voice retry"})
    assert created.status_code == 201, created.text
    return client, admin_auth_headers, created.json()["data"]["project_id"]


@pytest.mark.parametrize("route", ["upload-file", "quick-capture"])
@pytest.mark.parametrize(
    "bad_time",
    [
        {"source_file_created_at": "yesterday"},
        {"source_file_last_modified_at": "0001-01-01T00:00:00+14:00"},
        {"source_file_last_modified_ms": "1e500"},
        {"source_file_last_modified_ms": "253402300800000"},
    ],
    ids=["malformed", "utc-overflow", "nonfinite", "out-of-range"],
)
def test_bad_recording_clock_leaves_no_file_and_allows_a_corrected_retry(capture, route, bad_time):
    client, headers, project = capture
    storage = Path(client.app.state.settings.note_storage_path)
    audio = b"memo from the lab"

    def send(metadata):
        return client.post(
            f"/notes/{route}",
            headers=headers,
            data={
                "project_id": project,
                "metadata": json.dumps(metadata),
                "client_capture_id": "offline-memo",
            },
            files={"file": ("memo.wav", audio, "audio/wav")},
        )

    rejected = send(bad_time)
    assert rejected.status_code == 422, rejected.text
    assert not any(f.is_file() for f in storage.rglob("*"))
    listing = client.get("/notes", params={"project_id": project}, headers=headers)
    assert listing.json()["data"] == []

    corrected = {"source_file_last_modified_ms": 1769904000000}
    accepted = send(corrected)
    assert accepted.status_code == 201, accepted.text
    note = accepted.json()["data"]
    assert note["metadata"]["source_file_last_modified_at"] == "2026-02-01T00:00:00+00:00"
    assert client.get(f"/notes/{note['note_id']}/raw", headers=headers).content == audio
    replay = send(corrected)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["note_id"] == note["note_id"]


@pytest.mark.parametrize("route", ["typed", "audio"])
def test_invalid_transcript_cannot_replace_a_review_or_consume_a_capture_id(capture, route):
    client, headers, project = capture

    def send(text):
        data = {"project_id": project, "client_capture_id": "memo", "transcribed_text": text}
        if route == "typed":
            return client.post("/notes", headers=headers, json={**data, "raw_content": "Run"})
        return client.post(
            "/notes/upload-file",
            headers=headers,
            data=data,
            files={"file": ("memo.wav", b"memo", "audio/wav")},
        )

    invalid = "Pulse\x00additional words"
    rejected = send(invalid)
    assert rejected.status_code == 422, rejected.text
    created = send("Reviewed text")
    assert created.status_code == 201, created.text
    note = created.json()["data"]
    path = f"/notes/{note['note_id']}"
    edit = client.patch(path, headers=headers, json={"transcribed_text": invalid})
    assert edit.status_code == 422, edit.text
    assert client.get(path, headers=headers).json()["data"] == note
    retry = client.patch(path, headers=headers, json={"transcribed_text": "ΔF changed"})
    assert retry.status_code == 200, retry.text
    assert client.get(path, headers=headers).json()["data"]["transcribed_text"] == "ΔF changed"
