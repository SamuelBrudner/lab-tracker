from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from lab_tracker.graph_drafting import (
    GoogleGraphDraftClient,
)
from tests.support.drafts import create_project
from tests.support.drafts_patches import draft_patch
from tests.support.drafts_providers import FakeDraftClient


def test_voice_note_transcription_stores_editable_transcript(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    voice_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps(
                {
                    "capture_source": "mobile_capture",
                    "capture_kind": "voice",
                    "voice_note_type": "Observation",
                }
            ),
        },
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    ).json()["data"]
    fake_client = FakeDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        f"/notes/{voice_note['note_id']}/transcript",
        json={"prompt": "Rig 2 Fly 12"},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["transcribed_text"] == "Fly 12 tracked better after pulse onset."
    assert payload["metadata"]["transcript_status"] == "ready"
    assert payload["metadata"]["transcript_model"] == "fake-transcribe"
    assert (
        payload["metadata"]["transcript_source_storage_id"] == voice_note["raw_asset"]["storage_id"]
    )
    assert fake_client.transcription_calls[0]["audio_bytes"] == b"fake-audio-bytes"
    assert fake_client.transcription_calls[0]["content_type"] == "audio/webm"
    assert fake_client.transcription_calls[0]["prompt"] == "Rig 2 Fly 12"
    assert fake_client.closed is True

    edited = client.patch(
        f"/notes/{voice_note['note_id']}",
        json={"transcribed_text": "Edited transcript"},
        headers=admin_auth_headers,
    )

    assert edited.status_code == 200
    assert edited.json()["data"]["transcribed_text"] == "Edited transcript"


def test_voice_note_transcription_failure_redacts_provider_error_response_and_log(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    api_key = "nonstandard/google secret"
    project_id = create_project(client, admin_auth_headers)
    voice_note = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    ).json()["data"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert not request.url.query
        assert request.headers["x-goog-api-key"] == api_key
        return httpx.Response(
            429,
            text=(f"voice quota exceeded at https://provider.test/v1?key={api_key}&retry=true"),
        )

    client.app.state.graph_draft_client_factory = lambda settings: GoogleGraphDraftClient(
        api_key=api_key,
        model="gemini-test",
        transport=httpx.MockTransport(handler),
    )
    caplog.clear()

    response = client.post(
        f"/notes/{voice_note['note_id']}/transcript",
        headers=admin_auth_headers,
    )

    assert response.status_code == 422
    rendered_failure = response.text + caplog.text
    assert "voice quota exceeded" in rendered_failure
    assert api_key not in rendered_failure
    assert "?key=" not in rendered_failure


def test_photo_voice_bundle_draft_uses_image_and_voice_transcript_context(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    bundle_id = "bundle-1"
    image_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps(
                {
                    "capture_source": "mobile_capture",
                    "capture_kind": "image",
                    "capture_bundle_id": bundle_id,
                }
            ),
        },
        files={"file": ("notebook.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=admin_auth_headers,
    ).json()["data"]
    voice_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "transcribed_text": "Same protocol as last week. Fly 12 tracked better.",
            "metadata": json.dumps(
                {
                    "capture_source": "mobile_capture",
                    "capture_kind": "voice",
                    "capture_bundle_id": bundle_id,
                    "voice_note_type": "Observation",
                }
            ),
        },
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    ).json()["data"]
    fake_client = FakeDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        f"/notes/{image_note['note_id']}/graph-drafts",
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    payload = response.json()["data"]
    artifacts = payload["context_packet"]["source_artifacts"]
    assert {artifact["type"] for artifact in artifacts} == {"image", "audio"}
    assert any(
        artifact["note_id"] == voice_note["note_id"]
        and artifact["transcript_text"] == "Same protocol as last week. Fly 12 tracked better."
        for artifact in artifacts
    )
    assert payload["source_content_type"] == "image/jpeg"
    assert fake_client.calls[0]["image_bytes"] == b"fake-image-bytes"
    assert fake_client.calls[0]["content_type"] == "image/jpeg"
    assert fake_client.calls[0]["source_artifacts"] == artifacts


def test_saved_photo_voice_bundle_review_transcribes_drafts_and_commits(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    bundle_id = "saved-bundle-1"
    image_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps(
                {
                    "capture_source": "mobile_capture",
                    "capture_mode": "bundle",
                    "capture_kind": "image",
                    "capture_review_status": "pending_review",
                    "capture_bundle_id": bundle_id,
                    "capture_hint": "Rig 2 Fly 12",
                }
            ),
        },
        files={"file": ("notebook.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=admin_auth_headers,
    ).json()["data"]
    voice_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps(
                {
                    "capture_source": "mobile_capture",
                    "capture_mode": "bundle",
                    "capture_kind": "voice",
                    "capture_review_status": "pending_review",
                    "capture_bundle_id": bundle_id,
                    "voice_note_type": "Observation",
                    "transcript_status": "pending",
                }
            ),
        },
        files={"file": ("voice.webm", b"fake-audio-bytes", "audio/webm")},
        headers=admin_auth_headers,
    ).json()["data"]
    fake_client = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    blocked = client.post(
        f"/notes/{image_note['note_id']}/graph-drafts",
        headers=admin_auth_headers,
    )

    assert blocked.status_code == 422
    assert "editable transcript" in blocked.json()["error"]["message"]
    assert fake_client.calls == []

    transcript = client.post(
        f"/notes/{voice_note['note_id']}/transcript",
        json={"prompt": "Rig 2 Fly 12"},
        headers=admin_auth_headers,
    )

    assert transcript.status_code == 200
    assert transcript.json()["data"]["transcribed_text"] == (
        "Fly 12 tracked better after pulse onset."
    )
    assert fake_client.transcription_calls[0]["audio_bytes"] == b"fake-audio-bytes"

    draft = client.post(
        f"/notes/{image_note['note_id']}/graph-drafts",
        json={"user_hint": "Same protocol as last week."},
        headers=admin_auth_headers,
    )

    assert draft.status_code == 201
    draft_payload = draft.json()["data"]
    assert draft_payload["status"] == "ready"
    assert draft_payload["source_content_type"] == "image/jpeg"
    artifacts = draft_payload["context_packet"]["source_artifacts"]
    assert {artifact["type"] for artifact in artifacts} == {"image", "audio"}
    assert any(
        artifact["note_id"] == voice_note["note_id"]
        and artifact["transcript_text"] == "Fly 12 tracked better after pulse onset."
        and artifact["transcript_is_derived"] is True
        for artifact in artifacts
    )
    assert fake_client.calls[0]["graph_context"] == draft_payload["context_packet"]
    assert fake_client.calls[0]["source_artifacts"] == artifacts
    assert fake_client.calls[0]["user_hint"] == "Same protocol as last week."

    change_set_id = draft_payload["change_set_id"]
    for operation in draft_payload["operations"]:
        accepted = client.patch(
            f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
            json={"payload": operation["payload"], "status": "accepted"},
            headers=admin_auth_headers,
        )
        assert accepted.status_code == 200

    committed = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "Commit saved photo and voice bundle"},
        headers=admin_auth_headers,
    )

    assert committed.status_code == 200
    committed_payload = committed.json()["data"]
    assert committed_payload["status"] == "committed"
    assert [operation["status"] for operation in committed_payload["operations"]] == [
        "applied",
        "applied",
    ]
    question_id = committed_payload["operations"][0]["result_entity_id"]
    linked_notes = client.get(
        f"/notes?project_id={project_id}&target_entity_type=question&target_entity_id={question_id}",
        headers=admin_auth_headers,
    )
    assert linked_notes.status_code == 200
    assert linked_notes.json()["data"][0]["targets"][0]["entity_id"] == question_id
