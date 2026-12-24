"""A slow speech provider must respect edits and access changes during its call."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from tests.support.accounts import register_test_user


def _upload(client, headers, project_id, **data):
    return client.post(
        "/notes/upload-file",
        data={"project_id": project_id, **data},
        files={"file": ("voice.webm", b"audio", "audio/webm")},
        headers=headers,
    )


def _read(client, headers, path):
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


@contextmanager
def _pending_request(client, send):
    """Hold the provider response while a second HTTP request completes."""
    started = Event()
    resume = Event()

    class Provider:
        def transcribe_audio(self, **kwargs):
            if started.is_set():
                return {"text": kwargs.get("prompt") or "Second transcription"}
            started.set()
            if not resume.wait(timeout=15):
                raise TimeoutError("Transcription never resumed")
            return {"text": "First transcription"}

    client.app.state.graph_draft_client_factory = lambda settings: Provider()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send)
        try:
            assert started.wait(timeout=10), "Transcription never started"
            yield pending
        finally:
            resume.set()


@pytest.fixture
def project(client, admin_auth_headers):
    response = client.post("/projects", json={"name": "Transcripts"}, headers=admin_auth_headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["project_id"]


@pytest.mark.parametrize("edit", ["correct", "clear", "transcribe", "confirm"])
def test_delayed_transcript_keeps_the_newer_text_and_allows_an_explicit_retry(
    client, admin_auth_headers, project, edit
):
    headers = admin_auth_headers
    uploaded = _upload(client, headers, project, transcribed_text="First draft")
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]

    def transcribe():
        return client.post(f"{path}/transcript", headers=headers)

    with _pending_request(client, transcribe) as pending:
        if edit == "transcribe":
            newer = transcribe()
        elif edit == "confirm":
            # The later transcription confirms the first draft verbatim.
            newer = client.post(
                f"{path}/transcript", headers=headers, json={"prompt": "First draft"}
            )
        else:
            text = "Human correction" if edit == "correct" else None
            newer = client.patch(path, json={"transcribed_text": text}, headers=headers)
        assert newer.status_code == 200, newer.text

    assert _read(client, headers, path) == newer.json()["data"]
    assert pending.result().status_code == 409
    retry = client.post(f"{path}/transcript", headers=headers, json={"prompt": "New reading"})
    assert retry.status_code == 200, retry.text
    assert _read(client, headers, path)["transcribed_text"] == "New reading"


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
def test_losing_write_access_stops_a_pending_transcript(
    client, admin_auth_headers, project, automatic
):
    member = register_test_user(client)
    members = f"/projects/{project}/members"
    joined = client.post(
        members,
        headers=admin_auth_headers,
        json={"user_id": member.user_id, "role": "contributor"},
    )
    assert joined.status_code == 201, joined.text
    client.app.state.settings.auto_transcribe_voice_captures = automatic

    def submit():
        uploaded = _upload(client, member.headers, project)
        if automatic:
            return uploaded
        assert uploaded.status_code == 201, uploaded.text
        note_id = uploaded.json()["data"]["note_id"]
        return client.post(f"/notes/{note_id}/transcript", headers=member.headers)

    with _pending_request(client, submit) as pending:
        changed = client.patch(
            f"{members}/{member.user_id}", json={"role": "viewer"}, headers=admin_auth_headers
        )
        assert changed.status_code == 200, changed.text

    response = pending.result()
    assert response.status_code == (201 if automatic else 403), response.text
    [note] = _read(client, admin_auth_headers, f"/notes?project_id={project}")
    path = "/notes/" + note["note_id"]
    assert note["transcribed_text"] is None
    assert "transcript_provider" not in note["metadata"]
    assert client.post(f"{path}/transcript", headers=member.headers).status_code == 403
    retry = client.post(f"{path}/transcript", headers=admin_auth_headers)
    assert retry.status_code == 200, retry.text
    assert _read(client, admin_auth_headers, path)["transcribed_text"] == "Second transcription"


def test_manual_transcription_preserves_metadata_edit_made_mid_flight(
    client, admin_auth_headers, project
):
    headers = admin_auth_headers
    uploaded = _upload(client, headers, project)
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]

    with _pending_request(
        client, lambda: client.post(f"{path}/transcript", headers=headers)
    ) as job:
        edit = client.patch(path, headers=headers, json={"metadata": {"bench_flag": "checked"}})
        assert edit.status_code == 200, edit.text

    response = job.result()
    assert response.status_code == 200, response.text
    note = _read(client, headers, path)
    assert response.json()["data"] == note
    assert note["transcribed_text"] == "First transcription"
    assert note["metadata"]["transcript_status"] == "ready"
    assert note["metadata"]["bench_flag"] == "checked"


def test_auto_transcription_never_overwrites_human_edit_made_mid_flight(
    client, admin_auth_headers, project
):
    headers = admin_auth_headers
    client.app.state.settings.auto_transcribe_voice_captures = True

    def upload():
        return _upload(
            client, headers, project, metadata=json.dumps({"transcript_status": "pending"})
        )

    with _pending_request(client, upload) as job:
        [note] = _read(client, headers, f"/notes?project_id={project}")
        path = "/notes/" + note["note_id"]
        edit = client.patch(path, headers=headers, json={"transcribed_text": "Human correction"})
        assert edit.status_code == 200, edit.text

    assert job.result().status_code == 201
    saved = _read(client, headers, path)
    assert saved["transcribed_text"] == "Human correction"
    assert saved["metadata"]["transcript_status"] == "pending"
