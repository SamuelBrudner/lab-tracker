from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from lab_tracker.db_models import (
    GraphChangeSetModel,
)
from tests.support.drafts import (
    create_analysis_note,
    create_project,
    read_draft_pages,
    upload_image_note,
)
from tests.support.drafts_patches import draft_patch
from tests.support.drafts_providers import FakeDraftClient


def test_image_note_draft_stores_operations_and_context(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    fake_client = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "ready"
    assert payload["draft_mode"] == "graph_context"
    assert payload["summary"] == "Drafted project updates"
    assert payload["uncertain_fields"] == []
    assert payload["clarification_requests"] == []
    assert payload["source_note_id"] == note_id
    assert payload["source_content_type"] == "image/jpeg"
    assert payload["context_packet"]["project"]["id"] == project_id
    assert [operation["entity_type"] for operation in payload["operations"]] == [
        "question",
        "note",
    ]
    assert [operation["semantic_type"] for operation in payload["operations"]] == [
        "suggest_new_question",
        "create_note",
    ]
    assert payload["operations"][0]["status"] == "proposed"
    assert payload["operations"][0]["source_refs"][0]["source_note_ids"] == [note_id]
    assert (
        payload["operations"][0]["source_refs"][0]["source_note_ids_resolution"]
        == "single_source_fallback"
    )
    assert fake_client.calls[0]["content_type"] == "image/jpeg"
    assert fake_client.calls[0]["draft_mode"] == "graph_context"
    assert fake_client.calls[0]["graph_context"]["project"]["id"] == project_id
    assert fake_client.calls[0]["source_artifacts"][0]["type"] == "image"
    assert fake_client.calls[0]["user_hint"] is None
    assert fake_client.closed is True


def test_analysis_note_draft_stores_operations_and_context(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = create_analysis_note(client, admin_auth_headers, project_id)
    fake_client = FakeDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(f"/notes/{note_id}/analysis-graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "ready"
    assert payload["draft_mode"] == "graph_context"
    assert payload["prompt_version"] == "analysis-graph-draft-v5"
    assert payload["source_note_id"] == note_id
    assert payload["source_content_type"] == "text/markdown"
    assert payload["context_packet"]["project"]["id"] == project_id
    assert [operation["entity_type"] for operation in payload["operations"]] == [
        "question",
        "note",
    ]
    assert payload["operations"][0]["source_refs"][0]["source_note_ids"] == [note_id]
    assert (
        payload["operations"][0]["source_refs"][0]["source_note_ids_resolution"]
        == "single_source_fallback"
    )
    # The model receives the full note evidence text, not just a preview.
    assert "method_hash=abc123" in fake_client.calls[0]["evidence_text"]
    assert fake_client.calls[0]["project_context"]["project"]["id"] == project_id
    assert fake_client.closed is True


def test_analysis_note_draft_records_model_failure(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = create_analysis_note(client, admin_auth_headers, project_id)
    fake_client = FakeDraftClient(error="model unavailable")
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(f"/notes/{note_id}/analysis-graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "failed"
    assert payload["error_metadata"]["message"] == "model unavailable"
    assert payload["operations"] == []
    assert fake_client.closed is True


def test_unexpected_provider_error_durably_fails_request_scoped_claim(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)

    class ExplodingDraftClient(FakeDraftClient):
        timeout_seconds = 60.0

        def draft_from_note(self, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("unexpected provider adapter failure")

    exploding_client = ExplodingDraftClient()
    client.app.state.graph_draft_client_factory = lambda _settings: exploding_client
    failing_client = TestClient(client.app, raise_server_exceptions=False)
    try:
        response = failing_client.post(
            f"/notes/{note_id}/graph-drafts",
            headers=admin_auth_headers,
        )
    finally:
        failing_client.close()

    assert response.status_code == 500
    with client.app.state.db_session_factory() as session:
        row = session.scalar(
            select(GraphChangeSetModel).where(GraphChangeSetModel.source_note_id == note_id)
        )
        assert row is not None
        assert row.status == "failed"
        assert row.generation_claim_token is None
        assert row.generation_lease_expires_at is None
        assert row.error_metadata == {
            "category": "runner_error",
            "message": "unexpected provider adapter failure",
        }


def test_image_only_draft_requires_explicit_mode_and_records_warning_context(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    fake_client = FakeDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        f"/notes/{note_id}/graph-drafts",
        json={"mode": "image_only", "user_hint": "ignore graph context"},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "ready"
    assert payload["draft_mode"] == "image_only"
    assert payload["context_packet"]["mode"] == "image_only"
    assert "explicitly requested" in payload["context_packet"]["warning"]
    assert payload["context_packet"]["context_summary"]["counts"]["source_artifacts"] == 1
    assert "project" not in payload["context_packet"]
    assert fake_client.calls[0]["draft_mode"] == "image_only"
    assert fake_client.calls[0]["graph_context"]["mode"] == "image_only"
    assert fake_client.calls[0]["user_hint"] == "ignore graph context"


def test_graph_draft_rejects_untranscribed_voice_and_unsupported_raw_asset(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    voice_upload = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("voice.webm", b"audio", "audio/webm")},
        headers=admin_auth_headers,
    ).json()["data"]["note_id"]
    text_upload = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("capture.txt", b"text", "text/plain")},
        headers=admin_auth_headers,
    ).json()["data"]["note_id"]

    untranscribed_voice = client.post(
        f"/notes/{voice_upload}/graph-drafts",
        headers=admin_auth_headers,
    )
    non_image = client.post(f"/notes/{text_upload}/graph-drafts", headers=admin_auth_headers)

    assert untranscribed_voice.status_code == 422
    assert "editable transcript" in untranscribed_voice.json()["error"]["message"]
    assert non_image.status_code == 422
    assert "raw image asset, text note, or voice transcript" in non_image.json()["error"]["message"]


def test_gpt_failure_returns_stored_failed_draft(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        error="LAB_TRACKER_OPENAI_API_KEY must be set before drafting graph changes."
    )

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "failed"
    assert "OPENAI_API_KEY" in payload["error_metadata"]["message"]

    listed = client.get(
        f"/graph-drafts?source_note_id={note_id}",
        headers=admin_auth_headers,
    )
    assert listed.status_code == 200
    assert listed.json()["data"][0]["change_set_id"] == payload["change_set_id"]


def test_graph_draft_list_returns_paged_summaries_without_context_packets(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    draft_ids: list[str] = []
    sources = {}
    for _ in range(3):
        note_id = upload_image_note(client, admin_auth_headers, project_id)
        response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
        assert response.status_code == 201
        draft = response.json()["data"]
        assert draft["context_packet"]
        assert len(draft["operations"]) == 2
        draft_ids.append(draft["change_set_id"])
        sources[note_id] = draft["change_set_id"]

    for source, expected in sources.items():
        filtered = client.get(
            "/graph-drafts",
            params={"project_id": project_id, "source_note_id": source},
            headers=admin_auth_headers,
        )
        assert filtered.status_code == 200, filtered.text
        assert [item["change_set_id"] for item in filtered.json()["data"]] == [expected]

    summaries = read_draft_pages(
        client, admin_auth_headers, "/graph-drafts", total=3, project_id=project_id
    )
    assert [item["change_set_id"] for item in summaries] == draft_ids[::-1]
    for item in summaries:
        assert item["operation_count"] == 2
        assert item["source_note_count"] == 1
        assert "context_packet" not in item
        assert "operations" not in item

    detail = client.get(
        f"/graph-drafts/{summaries[1]['change_set_id']}",
        headers=admin_auth_headers,
    )
    assert detail.status_code == 200
    detail_payload = detail.json()["data"]
    assert detail_payload["context_packet"]
    assert len(detail_payload["operations"]) == 2


def test_malformed_or_unsupported_gpt_patch_returns_stored_failed_draft(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        {
            "summary": "bad",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                {
                    "client_ref": "bad",
                    "op": "delete",
                    "entity_type": "question",
                    "semantic_type": "suggest_new_question",
                    "target_entity_id": None,
                    "payload_json": "{}",
                    "rationale": "unsupported",
                    "confidence": 0.5,
                    "source_refs": [],
                }
            ],
        }
    )

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "failed"
    assert "invalid" in payload["error_metadata"]["message"]
    assert payload["error_metadata"]["category"] == "validation_error"
    assert payload["error_metadata"]["attempts"] == 3


def test_graph_context_draft_retries_schema_invalid_payload_with_trusted_feedback(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    invalid_patch = draft_patch(project_id)
    invalid_patch["operations"][0]["payload_json"] = json.dumps(
        {
            "project_id": project_id,
            "question_id": "display-only-id",
            "preview": "Does the new protocol improve yield?",
            "question_type": "descriptive",
        }
    )

    class RepairingDraftClient(FakeDraftClient):
        def draft_from_note(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            return invalid_patch if len(self.calls) == 1 else self.patch

    fake_client = RepairingDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "ready"
    assert len(fake_client.calls) == 2
    retry_context = fake_client.calls[1]["graph_context"]
    feedback = retry_context["generation_retry_feedback"]
    assert feedback["attempt"] == 1
    assert "text: Field required" in feedback["error"]
    assert "generation_retry_feedback" not in payload["context_packet"]


def test_analysis_draft_retries_schema_invalid_payload_with_trusted_feedback(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = create_analysis_note(client, admin_auth_headers, project_id)
    invalid_patch = draft_patch(project_id)
    invalid_patch["operations"][0]["payload_json"] = json.dumps(
        {
            "project_id": project_id,
            "title": "Does the new protocol improve yield?",
            "question_type": "broad",
        }
    )

    class RepairingAnalysisDraftClient(FakeDraftClient):
        def draft_from_analysis_evidence(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            return invalid_patch if len(self.calls) == 1 else self.patch

    fake_client = RepairingAnalysisDraftClient(draft_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        f"/notes/{note_id}/analysis-graph-drafts",
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "ready"
    assert len(fake_client.calls) == 2
    retry_context = fake_client.calls[1]["project_context"]
    assert "text: Field required" in retry_context["generation_retry_feedback"]["error"]
    assert "generation_retry_feedback" not in payload["context_packet"]


def test_generic_semantic_entity_operations_validate_operation_direction(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        {
            "summary": "generic create",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                {
                    "client_ref": "generic_note",
                    "op": "create",
                    "entity_type": "note",
                    "semantic_type": "create_entity",
                    "target_entity_id": None,
                    "payload_json": json.dumps(
                        {
                            "project_id": project_id,
                            "raw_content": "Generic note create is still supported.",
                        }
                    ),
                    "rationale": "No narrower semantic label fits.",
                    "confidence": 0.7,
                    "source_refs": [],
                }
            ],
        }
    )

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "ready"
    assert payload["operations"][0]["semantic_type"] == "create_entity"

    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        {
            "summary": "bad generic create",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                {
                    "client_ref": None,
                    "op": "update",
                    "entity_type": "note",
                    "semantic_type": "create_entity",
                    "target_entity_id": note_id,
                    "payload_json": json.dumps({"metadata": {"reviewed": True}}),
                    "rationale": "The semantic label disagrees with the op.",
                    "confidence": 0.7,
                    "source_refs": [],
                }
            ],
        }
    )

    rejected = client.post(
        f"/notes/{note_id}/graph-drafts",
        json={"user_hint": "Exercise invalid generic operation direction."},
        headers=admin_auth_headers,
    )

    assert rejected.status_code == 201
    failed_payload = rejected.json()["data"]
    assert failed_payload["status"] == "failed"
    assert "create_entity requires create op" in failed_payload["error_metadata"]["message"]


def test_model_output_with_unknown_existing_entity_id_returns_stored_failed_draft(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    unknown_question_id = "55555555-5555-4555-8555-555555555555"
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        {
            "summary": "bad link",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                {
                    "client_ref": "link1",
                    "op": "update",
                    "entity_type": "note",
                    "semantic_type": "link_note_to_question",
                    "target_entity_id": note_id,
                    "payload_json": json.dumps(
                        {
                            "targets": [
                                {
                                    "entity_type": "question",
                                    "entity_id": unknown_question_id,
                                }
                            ]
                        }
                    ),
                    "rationale": "The model referenced a question ID not in context.",
                    "confidence": 0.8,
                    "source_refs": [],
                }
            ],
        }
    )

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["status"] == "failed"
    assert "unknown question ID" in payload["error_metadata"]["message"]
