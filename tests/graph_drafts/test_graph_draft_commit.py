from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from lab_tracker.db_models import (
    GraphChangeOperationModel,
    GraphChangeSetModel,
)
from tests.support.drafts import create_project, upload_image_note
from tests.support.drafts_patches import draft_patch
from tests.support.drafts_providers import FakeDraftClient


def _hierarchy_draft_patch(project_id: str) -> dict[str, Any]:
    return {
        "summary": "Drafted a broad question with an atomic child.",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [
            {
                "client_ref": "broad_question",
                "op": "create",
                "entity_type": "question",
                "semantic_type": "suggest_new_question",
                "target_entity_id": None,
                "payload_json": json.dumps(
                    {
                        "project_id": project_id,
                        "text": "How does odor timing shape navigation?",
                        "question_type": "descriptive",
                        "status": "staged",
                    }
                ),
                "rationale": "The whiteboard frames a broad motivating question.",
                "confidence": 0.84,
                "source_refs": [{"label": "whiteboard", "quote": "odor timing", "region": None}],
            },
            {
                "client_ref": "atomic_question",
                "op": "create",
                "entity_type": "question",
                "semantic_type": "suggest_new_question",
                "target_entity_id": None,
                "payload_json": json.dumps(
                    {
                        "project_id": project_id,
                        "text": "Which odor-gap feature changes forward locomotion?",
                        "question_type": "hypothesis_driven",
                        "status": "staged",
                        "parent_question_ids": [{"$ref": "broad_question"}],
                    }
                ),
                "rationale": "The child isolates one testable behavior from the broad question.",
                "confidence": 0.77,
                "source_refs": [
                    {"label": "whiteboard", "quote": "forward locomotion", "region": None}
                ],
            },
        ],
    }


def test_graph_draft_commit_rejects_refs_to_rejected_operations(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )

    draft = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert draft.status_code == 201
    draft_payload = draft.json()["data"]
    change_set_id = draft_payload["change_set_id"]
    question_op, note_op = draft_payload["operations"]

    rejected = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{question_op['operation_id']}",
        json={"payload": question_op["payload"], "status": "rejected"},
        headers=admin_auth_headers,
    )
    assert rejected.status_code == 200

    accepted = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{note_op['operation_id']}",
        json={"payload": note_op["payload"], "status": "accepted"},
        headers=admin_auth_headers,
    )
    assert accepted.status_code == 200

    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "commit dangling ref"},
        headers=admin_auth_headers,
    )

    assert commit.status_code == 422
    assert "unavailable operation ref(s): q1" in commit.json()["error"]["message"]


def test_graph_draft_commit_rejects_already_claimed_draft(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    draft = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert draft.status_code == 201
    change_set_id = draft.json()["data"]["change_set_id"]

    with client.app.state.db_session_factory() as session:
        row = session.get(GraphChangeSetModel, change_set_id)
        row.status = "committing"
        session.commit()

    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "commit claimed draft"},
        headers=admin_auth_headers,
    )

    assert commit.status_code == 422
    assert "already being committed" in commit.json()["error"]["message"]


def test_edit_accept_and_commit_resolves_refs_into_canonical_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    draft = client.post(
        f"/notes/{note_id}/graph-drafts",
        headers=admin_auth_headers,
    ).json()["data"]
    change_set_id = draft["change_set_id"]

    for operation in draft["operations"]:
        response = client.patch(
            f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
            json={"payload": operation["payload"], "status": "accepted"},
            headers=admin_auth_headers,
        )
        assert response.status_code == 200

    before_commit = client.get(
        f"/questions?project_id={project_id}&search=whiteboard&limit=50&offset=0",
        headers=admin_auth_headers,
    )
    assert before_commit.json()["data"] == []

    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "Commit whiteboard draft"},
        headers=admin_auth_headers,
    )

    assert commit.status_code == 200
    committed = commit.json()["data"]
    assert committed["status"] == "committed"
    assert [operation["status"] for operation in committed["operations"]] == [
        "applied",
        "applied",
    ]
    question_id = committed["operations"][0]["result_entity_id"]
    assert UUID(question_id)

    question = client.get(f"/questions/{question_id}", headers=admin_auth_headers)
    assert question.status_code == 200
    question_payload = question.json()["data"]
    assert question_payload["origin"] == "ai_suggested"
    assert question_payload["change_set_id"] == change_set_id
    assert question_payload["origin_provider"] == "openai"
    assert question_payload["origin_model"] == "fake-gpt"
    assert question_payload["origin_prompt_version"] == "multimodal-graph-draft-v5"

    notes = client.get(
        f"/notes?project_id={project_id}&target_entity_type=question&target_entity_id={question_id}",
        headers=admin_auth_headers,
    )
    assert notes.status_code == 200
    note_payload = notes.json()["data"][0]
    assert note_payload["targets"][0]["entity_id"] == question_id
    assert note_payload["origin"] == "ai_suggested"
    assert note_payload["change_set_id"] == change_set_id
    assert note_payload["origin_model"] == "fake-gpt"


def test_commit_resolves_question_parent_refs(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        _hierarchy_draft_patch(project_id)
    )
    draft = client.post(
        f"/notes/{note_id}/graph-drafts",
        headers=admin_auth_headers,
    ).json()["data"]
    change_set_id = draft["change_set_id"]
    for operation in draft["operations"]:
        accepted = client.patch(
            f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
            json={"payload": operation["payload"], "status": "accepted"},
            headers=admin_auth_headers,
        )
        assert accepted.status_code == 200

    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "Commit question hierarchy"},
        headers=admin_auth_headers,
    )

    assert commit.status_code == 200
    committed = commit.json()["data"]
    parent_id = committed["operations"][0]["result_entity_id"]
    child_id = committed["operations"][1]["result_entity_id"]

    child = client.get(f"/questions/{child_id}", headers=admin_auth_headers)

    assert child.status_code == 200
    assert child.json()["data"]["parent_question_ids"] == [parent_id]


def test_operation_payload_edit_validates_without_mutating_canonical_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    draft = client.post(
        f"/notes/{note_id}/graph-drafts",
        headers=admin_auth_headers,
    ).json()["data"]
    operation = draft["operations"][0]

    edited = client.patch(
        f"/graph-drafts/{draft['change_set_id']}/operations/{operation['operation_id']}",
        json={"payload": {"project_id": project_id}, "status": "accepted"},
        headers=admin_auth_headers,
    )

    assert edited.status_code == 200
    edited_operation = edited.json()["data"]["operations"][0]
    assert edited_operation["status"] == "proposed"
    assert "text" in edited_operation["error_metadata"]["message"]

    questions = client.get(
        f"/questions?project_id={project_id}&limit=50&offset=0",
        headers=admin_auth_headers,
    )
    assert questions.status_code == 200
    assert questions.json()["data"] == []


def test_commit_rejects_accepted_empty_update_without_rewriting_provenance(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does an empty graph update change provenance?",
            "question_type": "descriptive",
            "hypothesis": "Canonical hypothesis",
        },
        headers=admin_auth_headers,
    )
    assert question_response.status_code == 201, question_response.text
    question = question_response.json()["data"]
    question_id = question["question_id"]
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    update_patch = {
        "summary": "Update one question.",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [
            {
                "client_ref": "question-update",
                "op": "update",
                "entity_type": "question",
                "semantic_type": "update_entity",
                "target_entity_id": question_id,
                "payload_json": json.dumps({"hypothesis": "Drafted hypothesis"}),
                "rationale": "The source proposes a revised hypothesis.",
                "confidence": 0.8,
                "source_refs": [],
            }
        ],
    }
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(update_patch)
    draft_response = client.post(
        f"/notes/{note_id}/graph-drafts",
        headers=admin_auth_headers,
    )
    assert draft_response.status_code == 201, draft_response.text
    draft = draft_response.json()["data"]
    operation = draft["operations"][0]
    accepted = client.patch(
        f"/graph-drafts/{draft['change_set_id']}/operations/{operation['operation_id']}",
        json={"payload": operation["payload"], "status": "accepted"},
        headers=admin_auth_headers,
    )
    assert accepted.status_code == 200, accepted.text

    # Simulate a stale/corrupt accepted row that bypassed review-time validation.
    # The commit/applier boundary must still fail closed before touching the entity.
    with client.app.state.db_session_factory() as session:
        row = session.get(GraphChangeOperationModel, operation["operation_id"])
        assert row is not None
        row.payload = {}
        session.commit()

    versions_path = f"/questions/{question_id}/versions"
    before = client.get(
        f"/questions/{question_id}",
        headers=admin_auth_headers,
    ).json()["data"]
    before_version_total = client.get(
        versions_path,
        headers=admin_auth_headers,
    ).json()["meta"]["total"]

    commit = client.post(
        f"/graph-drafts/{draft['change_set_id']}/commit",
        json={"message": "Must not apply an empty update"},
        headers=admin_auth_headers,
    )

    assert commit.status_code == 422, commit.text
    assert "must include at least one field" in commit.json()["error"]["message"]
    after = client.get(
        f"/questions/{question_id}",
        headers=admin_auth_headers,
    ).json()["data"]
    assert after == before
    assert after["origin"] == question["origin"]
    assert after["change_set_id"] == question["change_set_id"]
    assert (
        client.get(versions_path, headers=admin_auth_headers).json()["meta"]["total"]
        == before_version_total
    )
    persisted_draft = client.get(
        f"/graph-drafts/{draft['change_set_id']}",
        headers=admin_auth_headers,
    ).json()["data"]
    assert persisted_draft["status"] == "ready"
    assert persisted_draft["operations"][0]["status"] == "accepted"


def test_commit_failure_rolls_back_canonical_changes(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    failing_patch = draft_patch(project_id)
    failing_patch["operations"][1] = {
        "client_ref": "dataset1",
        "op": "create",
        "entity_type": "dataset",
        "semantic_type": "suggest_new_dataset",
        "target_entity_id": None,
        "payload_json": json.dumps(
            {
                "project_id": project_id,
                "primary_question_id": {"$ref": "q1"},
                "status": "committed",
            }
        ),
        "rationale": "This should fail because the drafted question is not active.",
        "confidence": 0.6,
        "source_refs": [{"label": "whiteboard", "quote": "dataset", "region": None}],
    }
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(failing_patch)
    draft = client.post(
        f"/notes/{note_id}/graph-drafts",
        headers=admin_auth_headers,
    ).json()["data"]
    change_set_id = draft["change_set_id"]
    for operation in draft["operations"]:
        accepted = client.patch(
            f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
            json={"payload": operation["payload"], "status": "accepted"},
            headers=admin_auth_headers,
        )
        assert accepted.status_code == 200

    failed_commit = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "Should rollback"},
        headers=admin_auth_headers,
    )

    assert failed_commit.status_code == 422
    questions = client.get(
        f"/questions?project_id={project_id}&search=whiteboard&limit=50&offset=0",
        headers=admin_auth_headers,
    )
    assert questions.status_code == 200
    assert questions.json()["data"] == []


def test_graph_commit_checks_access_and_rolls_back_a_late_note_conflict(
    client, admin_auth_headers, scoped_project_member
):
    owner = admin_auth_headers
    viewer = scoped_project_member.member_headers
    project = scoped_project_member.visible_project_id
    source = upload_image_note(client, owner, project)
    existing = client.post(
        "/notes",
        json={"project_id": project, "raw_content": "Original", "client_capture_id": "taken"},
        headers=owner,
    )
    assert existing.status_code == 201
    # The second write needs the newly created question and conflicts with
    # a capture key already in use. Neither write should survive that failure.
    patch = draft_patch(project)
    note = patch["operations"][1]
    note["payload_json"] = json.dumps(
        {**json.loads(note["payload_json"]), "client_capture_id": "taken"}
    )
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(patch)
    generated = client.post(f"/notes/{source}/graph-drafts", headers=owner)
    assert generated.status_code == 201, generated.text
    draft = generated.json()["data"]
    assert draft["status"] == "ready"
    url = "/graph-drafts/" + draft["change_set_id"]

    def records():
        def read(path):
            response = client.get(path, params={"project_id": project}, headers=viewer)
            assert response.status_code == 200, response.text
            return response.json()["data"]

        return read("/questions"), read("/notes")

    before = records()
    assert client.post(url + "/accept-all", headers=viewer).status_code == 403
    accepted = client.post(url + "/accept-all", headers=owner)
    assert accepted.status_code == 200, accepted.text

    def commit(headers):
        return client.post(url + "/commit", json={"message": "Review"}, headers=headers)

    assert commit(viewer).status_code == 403
    assert records() == before
    conflict = commit(owner)
    assert conflict.status_code == 409, conflict.text
    assert records() == before
    original = client.get("/notes/" + existing.json()["data"]["note_id"], headers=viewer)
    assert original.status_code == 200, original.text
    assert original.json()["data"]["raw_content"] == "Original"
    assert original.json()["data"]["client_capture_id"] == "taken"
    saved = client.get(url, headers=owner).json()["data"]
    assert saved["status"] == "ready"
    assert saved["operations"] == accepted.json()["data"]["operations"]

    second = saved["operations"][1]
    corrected = client.patch(
        url + "/operations/" + second["operation_id"],
        json={"payload": {**second["payload"], "client_capture_id": "free"}, "status": "accepted"},
        headers=owner,
    )
    assert corrected.status_code == 200, corrected.text
    committed = commit(owner)
    assert committed.status_code == 200, committed.text
    questions, notes = records()
    (question,) = questions
    (added,) = [row for row in notes if row["client_capture_id"] == "free"]
    assert added["targets"] == [{"entity_type": "question", "entity_id": question["question_id"]}]
    assert len(notes) == len(before[1]) + 1
