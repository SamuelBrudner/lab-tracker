"""Opt-in background transcription of uploaded audio captures."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from lab_tracker.db_models import UsageEventModel
from lab_tracker.graph_drafting import GraphDraftingError


class FakeTranscriptionClient:
    provider = "fake"
    model = "fake-gpt"
    transcription_model = "fake-transcribe"

    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.transcription_calls: list[dict[str, Any]] = []
        self.closed = False

    def transcribe_audio(
        self,
        *,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        self.transcription_calls.append(
            {
                "audio_bytes": audio_bytes,
                "content_type": content_type,
                "filename": filename,
                "prompt": prompt,
            }
        )
        if self.error:
            raise GraphDraftingError(self.error)
        return {"text": "Fly 12 tracked better after pulse onset."}

    def close(self) -> None:
        self.closed = True


def _project(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post("/projects", json={"name": "Auto transcribe"}, headers=headers)
    assert response.status_code == 201
    return response.json()["data"]["project_id"]


def _get_note(client: TestClient, headers: dict[str, str], note_id: str) -> dict[str, Any]:
    response = client.get(f"/notes/{note_id}", headers=headers)
    assert response.status_code == 200
    return response.json()["data"]


def _enable_auto_transcription(client: TestClient) -> None:
    client.app.state.settings.auto_transcribe_voice_captures = True


def test_uploaded_audio_note_is_transcribed_in_the_background(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_auto_transcription(client)
    project_id = _project(client, admin_auth_headers)
    fake_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    response = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps(
                {
                    "capture_hint": "Rig 2 Fly 12",
                    "transcript_status": "pending",
                }
            ),
        },
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    # The response body is rendered before the post-response task runs.
    assert response.json()["data"]["transcribed_text"] is None
    note = _get_note(client, admin_auth_headers, response.json()["data"]["note_id"])
    assert note["transcribed_text"] == "Fly 12 tracked better after pulse onset."
    assert note["metadata"]["transcript_status"] == "ready"
    assert note["metadata"]["transcript_model"] == "fake-transcribe"
    assert fake_client.transcription_calls[0]["audio_bytes"] == b"fake-audio-bytes"
    assert fake_client.transcription_calls[0]["content_type"] == "audio/webm"
    assert fake_client.transcription_calls[0]["prompt"] == "Rig 2 Fly 12"
    assert fake_client.closed is True


def test_quick_capture_audio_is_transcribed_without_capture_metadata(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_auto_transcription(client)
    project_id = _project(client, admin_auth_headers)
    fake_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    response = client.post(
        "/notes/quick-capture",
        data={"project_id": project_id},
        files={"file": ("memo.m4a", b"quick-audio-bytes", "audio/mp4")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    note = _get_note(client, admin_auth_headers, response.json()["data"]["note_id"])
    assert note["transcribed_text"] == "Fly 12 tracked better after pulse onset."
    assert note["metadata"]["transcript_status"] == "ready"
    assert fake_client.transcription_calls[0]["prompt"] is None
    assert fake_client.closed is True


def test_failed_auto_transcription_is_fail_soft_and_manual_path_still_works(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_auto_transcription(client)
    client.app.state.settings.usage_events = True
    project_id = _project(client, admin_auth_headers)
    failing_client = FakeTranscriptionClient(error="provider unavailable")
    client.app.state.graph_draft_client_factory = lambda _settings: failing_client

    response = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps({"transcript_status": "pending"}),
        },
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    note_id = response.json()["data"]["note_id"]
    note = _get_note(client, admin_auth_headers, note_id)
    assert note["transcribed_text"] is None
    assert note["metadata"]["transcript_status"] == "pending"
    assert "auto_transcription_claim_id" not in note["metadata"]
    assert "auto_transcription_claimed_at" not in note["metadata"]
    assert failing_client.transcription_calls != []
    assert failing_client.closed is True

    with client.app.state.db_session_factory() as session:
        failed_events = list(
            session.scalars(
                select(UsageEventModel).where(
                    UsageEventModel.verb == "transcribe",
                    UsageEventModel.resource_id == note_id,
                )
            )
        )
    assert len(failed_events) == 1
    assert failed_events[0].outcome == "error"
    assert failed_events[0].surface == "http"

    working_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: working_client
    manual = client.post(
        f"/notes/{note_id}/transcript",
        json={"prompt": "Rig 2 Fly 12"},
        headers=admin_auth_headers,
    )

    assert manual.status_code == 200
    assert manual.json()["data"]["transcribed_text"] == (
        "Fly 12 tracked better after pulse onset."
    )
    assert manual.json()["data"]["metadata"]["transcript_status"] == "ready"


def test_default_disabled_setting_skips_paid_provider_call(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = _project(client, admin_auth_headers)
    fake_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client
    client.app.state.settings.auto_transcribe_voice_captures = False

    response = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    note = _get_note(client, admin_auth_headers, response.json()["data"]["note_id"])
    assert note["transcribed_text"] is None
    assert fake_client.transcription_calls == []


def test_non_audio_and_pretranscribed_uploads_do_not_call_provider(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_auto_transcription(client)
    project_id = _project(client, admin_auth_headers)
    fake_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    image = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("notebook.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=admin_auth_headers,
    )
    audio = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "transcribed_text": "Already transcribed locally.",
        },
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    )

    assert image.status_code == 201
    assert audio.status_code == 201
    assert fake_client.transcription_calls == []


@pytest.mark.parametrize("action", ["type", "clear", "remove-hint"])
def test_background_upload_honors_edits_before_transcription_starts(
    client: TestClient, admin_auth_headers: dict[str, str], action: str
) -> None:
    headers = admin_auth_headers
    project = _project(client, headers)
    _enable_auto_transcription(client)
    starting = Event()
    ready = Event()
    provider = FakeTranscriptionClient()

    def connect(settings):
        starting.set()
        if not ready.wait(timeout=15):
            raise TimeoutError("Provider setup never resumed")
        return provider

    client.app.state.graph_draft_client_factory = connect
    with ThreadPoolExecutor(max_workers=1) as pool:
        upload = pool.submit(
            client.post,
            "/notes/upload-file",
            data={
                "project_id": project,
                "metadata": json.dumps(
                    {"capture_hint": "sensitive rig label", "transcript_status": "pending"}
                ),
            },
            files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
            headers=headers,
        )
        try:
            assert starting.wait(timeout=10), "Provider setup never started"
            listing = client.get("/notes", headers=headers, params={"project_id": project})
            assert listing.status_code == 200, listing.text
            [note] = listing.json()["data"]
            path = "/notes/" + note["note_id"]
            if action == "remove-hint":
                edit = {"metadata": {"transcript_status": "pending"}}
            elif action == "type":
                edit = {"transcribed_text": "Human transcript before task."}
            else:
                edit = {
                    "transcribed_text": "",
                    "metadata": {
                        **note["metadata"],
                        "transcript_edited_at": "2026-12-26T12:00:00Z",
                    },
                }
            response = client.patch(path, json=edit, headers=headers)
            assert response.status_code == 200, response.text
        finally:
            ready.set()

    assert upload.result().status_code == 201
    saved = _get_note(client, headers, note["note_id"])
    if action == "remove-hint":
        assert saved["transcribed_text"] == "Fly 12 tracked better after pulse onset."
        [request] = provider.transcription_calls
        assert request["prompt"] is None
    else:
        assert saved == response.json()["data"]
        assert provider.transcription_calls == []
        if action == "clear":
            # The editor can still request a new transcript explicitly.
            retry = client.post(f"{path}/transcript", headers=headers)
            assert retry.status_code == 200, retry.text
            saved = _get_note(client, headers, note["note_id"])
            assert saved["transcribed_text"] == "Fly 12 tracked better after pulse onset."


def test_idempotent_audio_replay_does_not_schedule_a_second_paid_call(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_auto_transcription(client)
    project_id = _project(client, admin_auth_headers)
    fake_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client
    form = {
        "client_capture_id": "stable-mobile-capture-id",
        "project_id": project_id,
        "metadata": json.dumps(
            {
                "capture_hint": "Rig 2 Fly 12",
                "transcript_status": "pending",
            }
        ),
    }
    files = {"file": ("voice.webm", b"same-audio-bytes", "audio/webm")}

    created = client.post(
        "/notes/upload-file",
        data=form,
        files=files,
        headers=admin_auth_headers,
    )
    replayed = client.post(
        "/notes/upload-file",
        data=form,
        files=files,
        headers=admin_auth_headers,
    )

    assert created.status_code == 201
    assert replayed.status_code == 200
    assert replayed.json()["data"]["note_id"] == created.json()["data"]["note_id"]
    assert replayed.json()["data"]["transcribed_text"] == (
        "Fly 12 tracked better after pulse onset."
    )
    assert len(fake_client.transcription_calls) == 1


def test_auto_transcription_records_content_free_usage_event(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_auto_transcription(client)
    client.app.state.settings.usage_events = True
    project_id = _project(client, admin_auth_headers)
    fake_client = FakeTranscriptionClient()
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    response = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("voice.webm", b"private-audio", "audio/webm")},
        headers=admin_auth_headers,
    )
    assert response.status_code == 201

    with client.app.state.db_session_factory() as session:
        events = list(
            session.scalars(
                select(UsageEventModel).where(
                    UsageEventModel.verb == "transcribe",
                    UsageEventModel.resource_id == response.json()["data"]["note_id"],
                )
            )
        )

    assert len(events) == 1
    assert events[0].project_id == UUID(project_id)
    assert events[0].outcome == "ok"
    assert events[0].surface == "http"
