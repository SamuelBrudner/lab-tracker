from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from lab_tracker.db_models import (
    GraphChangeSetModel,
    UsageEventModel,
)
from tests.support.drafts import (
    accept_all_and_commit,
    create_analysis_note,
    create_project,
    upload_image_note,
)
from tests.support.drafts_patches import draft_patch
from tests.support.drafts_providers import FakeDraftClient


def _revised_draft_patch(project_id: str) -> dict[str, Any]:
    """A revised patch with a single operation (was two), to prove regeneration."""
    return {
        "summary": "Revised per reviewer: keep only the protocol question.",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [draft_patch(project_id)["operations"][0]],
    }


def test_revise_graph_draft_regenerates_operations_from_feedback(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    initial = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: initial
    created = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers).json()[
        "data"
    ]
    change_set_id = created["change_set_id"]
    assert len(created["operations"]) == 2

    # A revision is a new provider call and must refresh stale generation
    # provenance on the persisted change set.
    with client.app.state.db_session_factory() as session:
        row = session.get(GraphChangeSetModel, change_set_id)
        assert row is not None
        row.prompt_version = "multimodal-graph-draft-v1"
        session.commit()

    revised_patch = _revised_draft_patch(project_id)
    revised_text = "Does the new protocol improve the yield on day two?"
    proposal = revised_patch["operations"][0]
    proposal["payload_json"] = json.dumps(
        {**json.loads(proposal["payload_json"]), "text": revised_text}
    )
    revised_client = FakeDraftClient(revised_patch)
    client.app.state.graph_draft_client_factory = lambda settings: revised_client
    feedback = "Drop the note operation and narrow the question to day two."
    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": feedback},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["change_set_id"] == change_set_id
    assert body["status"] == "ready"
    (revised,) = body["operations"]
    assert revised["status"] == "proposed"
    assert revised["entity_type"] == "question"
    assert revised["payload"]["text"] == revised_text
    assert body["summary"].startswith("Revised per reviewer")
    assert body["prompt_version"] == "multimodal-graph-draft-v5"
    assert body["operations"][0]["source_refs"][0]["source_note_ids"] == [note_id]
    assert (
        body["operations"][0]["source_refs"][0]["source_note_ids_resolution"]
        == "single_source_fallback"
    )

    # The model was seeded with the feedback AND the prior operations.
    hint = revised_client.calls[0]["user_hint"]
    assert "REVISION REQUEST" in hint
    assert feedback in hint
    assert "Previously proposed operations" in hint
    assert "suggest_new_question" in hint

    reloaded = client.get(f"/graph-drafts/{change_set_id}", headers=admin_auth_headers)
    assert reloaded.json()["data"]["operations"] == [revised]
    committed = accept_all_and_commit(client, admin_auth_headers, change_set_id)
    assert committed.status_code == 200, committed.text
    (applied,) = committed.json()["data"]["operations"]
    params = {"project_id": project_id}
    questions = client.get("/questions", params=params, headers=admin_auth_headers)
    (question,) = questions.json()["data"]
    assert question["question_id"] == applied["result_entity_id"]
    assert question["text"] == revised_text
    notes = client.get("/notes", params=params, headers=admin_auth_headers)
    assert [row["note_id"] for row in notes.json()["data"]] == [note_id]


def test_revise_graph_draft_freezes_original_capture_bundle_sources(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    bundle_id = "revision-freeze-bundle"
    image_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps({"capture_bundle_id": bundle_id}),
        },
        files={"file": ("original.png", b"original-image", "image/png")},
        headers=admin_auth_headers,
    ).json()["data"]
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    created = client.post(
        f"/notes/{image_note['note_id']}/graph-drafts",
        headers=admin_auth_headers,
    ).json()["data"]
    original_artifacts = created["context_packet"]["source_artifacts"]

    late_note = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps({"capture_bundle_id": bundle_id}),
        },
        files={"file": ("late.png", b"late-image", "image/png")},
        headers=admin_auth_headers,
    ).json()["data"]
    revised_patch = _revised_draft_patch(project_id)
    revised_patch["operations"][0]["source_refs"][0]["source_note_ids"] = [image_note["note_id"]]
    revised_client = FakeDraftClient(revised_patch)
    client.app.state.graph_draft_client_factory = lambda settings: revised_client

    response = client.post(
        f"/graph-drafts/{created['change_set_id']}/revise",
        data={"feedback": "Tighten the original proposal."},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    assert revised_client.calls[0]["source_artifacts"] == original_artifacts
    assert revised_client.calls[0]["graph_context"]["source_artifacts"] == original_artifacts
    assert response.json()["data"]["context_packet"]["source_artifacts"] == (original_artifacts)
    assert late_note["note_id"] not in {
        artifact["note_id"] for artifact in revised_client.calls[0]["source_artifacts"]
    }


def test_revise_graph_draft_requires_feedback(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    change_set_id = client.post(
        f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers
    ).json()["data"]["change_set_id"]

    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "   "},
        headers=admin_auth_headers,
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "typed", ["", "Also drop the dataset link."], ids=["voice", "voice-and-text"]
)
def test_revision_keeps_dictation_and_any_typed_feedback(client, admin_auth_headers, typed):
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    initial = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: initial
    change_set_id = client.post(
        f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers
    ).json()["data"]["change_set_id"]

    recording = b"\x1aE\xdf\xa3\x00reviewer feedback\xff"
    transcript = "Keep only the protocol question."

    class Reviewer(FakeDraftClient):
        def transcribe_audio(self, *, audio_bytes, content_type, **kwargs):
            assert audio_bytes == recording
            assert content_type == "audio/webm"
            return {"text": transcript}

        def draft_from_note(self, *, user_hint, **kwargs):
            if transcript in user_hint and typed in user_hint:
                return _revised_draft_patch(project_id)
            return draft_patch(project_id)

    client.app.state.graph_draft_client_factory = lambda settings: Reviewer()
    path = f"/graph-drafts/{change_set_id}"
    response = client.post(
        f"{path}/revise",
        data={"feedback": typed} if typed else {},
        files={"audio": ("feedback.webm", recording, "audio/webm")},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200, response.text
    saved = client.get(path, headers=admin_auth_headers).json()["data"]
    (question,) = saved["operations"]
    assert question["entity_type"] == "question"
    (revision,) = saved["context_packet"]["reviewer_revisions"]
    assert revision["dictated"] is True
    assert transcript in revision["feedback"]
    if typed:
        assert typed in revision["feedback"]


def test_revise_graph_draft_passes_image_attachment_to_model(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    initial = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: initial
    change_set_id = client.post(
        f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers
    ).json()["data"]["change_set_id"]

    revised_client = FakeDraftClient(_revised_draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: revised_client
    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "Use the corrected schematic I attached."},
        files={"attachments": ("schematic.png", b"fake-png-bytes", "image/png")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    extra_images = revised_client.calls[0]["extra_images"]
    assert len(extra_images) == 1
    assert extra_images[0]["content_type"] == "image/png"
    assert extra_images[0]["image_bytes"] == b"fake-png-bytes"
    # The attachment is referenced in the model hint for grounding.
    assert "schematic.png" in revised_client.calls[0]["user_hint"]
    body = response.json()["data"]
    marker = body["context_packet"]["review_attachment_evidence"]
    assert marker == {
        "status": "unavailable",
        "reason": "revision_attachments_not_persisted",
        "attachment_labels": ["schematic.png"],
        "message": (
            "Reviewer attachment previews are unavailable because revision "
            "attachments are not persisted."
        ),
    }
    assert (
        body["operations"][0]["source_refs"][0]["source_note_ids_resolution"] == "ambiguous_bundle"
    )
    assert body["context_packet"]["reviewer_revisions"][-1]["review_attachment_evidence"] == marker

    # A later text-only revision still contains operations influenced by the
    # unpersisted attachment, so it must preserve the warning and ambiguity.
    follow_up = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "Tighten the wording once more."},
        headers=admin_auth_headers,
    )
    assert follow_up.status_code == 200
    follow_up_body = follow_up.json()["data"]
    assert follow_up_body["context_packet"]["review_attachment_evidence"] == marker
    assert (
        follow_up_body["operations"][0]["source_refs"][0]["source_note_ids_resolution"]
        == "ambiguous_bundle"
    )


def test_revise_graph_draft_image_only_attachment_without_text(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    initial = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: initial
    change_set_id = client.post(
        f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers
    ).json()["data"]["change_set_id"]

    revised_client = FakeDraftClient(_revised_draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: revised_client
    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        files={"attachments": ("schematic.png", b"fake-png-bytes", "image/png")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    assert len(revised_client.calls[0]["extra_images"]) == 1


def test_revise_graph_draft_rejects_non_image_attachment(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    change_set_id = client.post(
        f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers
    ).json()["data"]["change_set_id"]

    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "Consider this spreadsheet."},
        files={"attachments": ("data.csv", b"a,b,c", "text/csv")},
        headers=admin_auth_headers,
    )
    assert response.status_code == 422


def test_revise_graph_draft_enforces_cumulative_cap_without_content_length(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    change_set_id = client.post(
        f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers
    ).json()["data"]["change_set_id"]

    # Each file is under the cap; together they exceed it. Send the multipart
    # body as a generator so the request is chunked (no Content-Length) and the
    # pre-read header guard cannot fire — only the streaming cap can reject it.
    client.app.state.settings.max_upload_bytes = 1024
    boundary = "sizecapboundary"

    def part(name: str, filename: str, content_type: str, payload: bytes) -> bytes:
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
        )
        return head.encode() + payload + b"\r\n"

    body = (
        part("audio", "feedback.webm", "audio/webm", b"a" * 700)
        + part("attachments", "photo.png", "image/png", b"b" * 700)
        + f"--{boundary}--\r\n".encode()
    )

    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        content=iter([body]),
        headers={
            **admin_auth_headers,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    assert response.status_code == 413


def test_revise_graph_draft_keeps_draft_on_model_failure(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    created = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers).json()[
        "data"
    ]
    change_set_id = created["change_set_id"]
    assert len(created["operations"]) == 2

    def saved_state():
        def read(path, **params):
            response = client.get(path, params=params, headers=admin_auth_headers)
            assert response.status_code == 200, response.text
            return response.json()["data"]

        return (
            read(f"/graph-drafts/{change_set_id}"),
            read("/graph-drafts", project_id=project_id),
            read("/questions", project_id=project_id),
            read("/notes", project_id=project_id),
        )

    before = saved_state()

    api_key = "AIza" + ("0" * 35)
    failing = FakeDraftClient(
        error=(f"model exploded for {api_key} at https://provider.test/v1?key={api_key}&retry=true")
    )
    client.app.state.graph_draft_client_factory = lambda settings: failing
    caplog.clear()
    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "Try again with fewer operations."},
        headers=admin_auth_headers,
    )
    assert response.status_code == 422
    rendered_failure = response.text + caplog.text
    assert "model exploded" in rendered_failure
    assert api_key not in rendered_failure
    assert "?key=" not in rendered_failure

    assert saved_state() == before


def _submit_and_reject(client: TestClient, headers: dict[str, str], change_set_id: str) -> None:
    """Close a draft that accepted nothing: the submit itself is the rejection."""
    submitted = client.post(
        f"/graph-drafts/{change_set_id}/submit",
        json={"review_note": "Try a different framing."},
        headers=headers,
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["data"]["status"] == "rejected"


def test_redrafting_note_after_rejection_generates_new_draft(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    """A rejected draft must not satisfy idempotent reuse for the same note."""
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    fake = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake
    first = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert first.status_code == 201, first.text
    first_id = first.json()["data"]["change_set_id"]
    _submit_and_reject(client, admin_auth_headers, first_id)

    second = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert second.status_code == 201, second.text
    second_data = second.json()["data"]
    assert second_data["change_set_id"] != first_id
    assert second_data["status"] == "ready"
    assert len(fake.calls) == 2
    # The rejected draft keeps its review history.
    original = client.get(f"/graph-drafts/{first_id}", headers=admin_auth_headers)
    assert original.json()["data"]["status"] == "rejected"
    assert original.json()["data"]["review_note"] == "Try a different framing."
    assert len(original.json()["data"]["operations"]) == 2

    # The live re-draft is itself idempotent until it is rejected too.
    repeat = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert repeat.json()["data"]["change_set_id"] == second_data["change_set_id"]
    assert len(fake.calls) == 2

    _submit_and_reject(client, admin_auth_headers, second_data["change_set_id"])
    third = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert third.json()["data"]["change_set_id"] not in {
        first_id,
        second_data["change_set_id"],
    }
    assert third.json()["data"]["status"] == "ready"
    assert len(fake.calls) == 3


def test_redrafting_analysis_note_after_rejection_generates_new_draft(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = create_analysis_note(client, admin_auth_headers, project_id)
    fake = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake
    path = f"/notes/{note_id}/analysis-graph-drafts"
    first_id = client.post(path, headers=admin_auth_headers).json()["data"]["change_set_id"]
    _submit_and_reject(client, admin_auth_headers, first_id)

    second = client.post(path, headers=admin_auth_headers)

    assert second.status_code == 201, second.text
    assert second.json()["data"]["change_set_id"] != first_id
    assert second.json()["data"]["status"] == "ready"
    assert len(fake.calls) == 2


def test_revise_graph_draft_records_exactly_one_usage_event(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    client.app.state.settings.usage_events = True
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    initial = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: initial
    created = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert created.status_code == 201, created.text
    change_set_id = created.json()["data"]["change_set_id"]
    with client.app.state.db_session_factory() as session:
        before = set(session.scalars(select(UsageEventModel.event_id)).all())

    revised_client = FakeDraftClient(_revised_draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: revised_client
    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "Keep only the protocol question."},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    with client.app.state.db_session_factory() as session:
        new_events = [
            row
            for row in session.scalars(select(UsageEventModel)).all()
            if row.event_id not in before
        ]
        assert [(row.verb, row.resource_type) for row in new_events] == [
            ("update", "graph_change_set")
        ]
        assert str(new_events[0].resource_id) == change_set_id
        assert str(new_events[0].project_id) == project_id


def test_redraft_after_rejection_seeds_model_with_rejected_operations_and_review_notes(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    fake = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake
    first = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert first.status_code == 201, first.text
    first_data = first.json()["data"]
    first_id = first_data["change_set_id"]
    question_operation = first_data["operations"][0]
    rejected = client.patch(
        f"/graph-drafts/{first_id}/operations/{question_operation['operation_id']}",
        json={
            "payload": question_operation["payload"],
            "status": "rejected",
            "review_note": "Not a question",
        },
        headers=admin_auth_headers,
    )
    assert rejected.status_code == 200, rejected.text
    _submit_and_reject(client, admin_auth_headers, first_id)

    second = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert second.status_code == 201, second.text
    second_id = second.json()["data"]["change_set_id"]
    assert second_id != first_id
    assert fake.calls[0]["user_hint"] is None
    hint = fake.calls[1]["user_hint"]
    assert hint.startswith("REJECTED DRAFT.")
    assert "Try a different framing." in hint
    assert "(reviewer note: Not a question)" in hint
    assert "[rejected] suggest_new_question on question" in hint
    assert "<prior_proposed_operations>" in hint
    # The persisted re-draft records what it was seeded with and why.
    stored = client.get(f"/graph-drafts/{second_id}", headers=admin_auth_headers)
    assert stored.status_code == 200
    context_packet = stored.json()["data"]["context_packet"]
    assert context_packet["prior_rejection"]["change_set_id"] == first_id
    assert context_packet["prior_rejection"]["review_note"] == "Try a different framing."
    assert context_packet["prior_rejection"]["rejected_operation_count"] == 2
    assert context_packet["user_hint"] == hint
    # The fenced hint also reaches the model inside the packet.
    assert fake.calls[1]["graph_context"]["prior_rejection"]["change_set_id"] == first_id


def test_revise_hint_carries_per_operation_review_notes(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    created = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers).json()[
        "data"
    ]
    change_set_id = created["change_set_id"]
    note_operation = created["operations"][1]
    rejected = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{note_operation['operation_id']}",
        json={
            "payload": note_operation["payload"],
            "status": "rejected",
            "review_note": "Drop this note",
        },
        headers=admin_auth_headers,
    )
    assert rejected.status_code == 200, rejected.text

    revised_client = FakeDraftClient(_revised_draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: revised_client
    response = client.post(
        f"/graph-drafts/{change_set_id}/revise",
        data={"feedback": "Keep only the protocol question."},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    hint = revised_client.calls[0]["user_hint"]
    assert hint.startswith("REVISION REQUEST.")
    assert "[rejected] create_note on note" in hint
    assert "(reviewer note: Drop this note)" in hint
    assert "[proposed] suggest_new_question on question" in hint
    assert "Reviewer feedback (authoritative): Keep only the protocol question." in hint
