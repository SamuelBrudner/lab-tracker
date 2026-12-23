"""Automatic review after a drafting pass and its effect on the saved records."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.api import LabTrackerAPI
from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.auth import (
    AuthContext,
    Role,
)
from lab_tracker.capture_setup_catalog import RESPONSE_FIELD, RESULT_PACKET_KEY
from lab_tracker.errors import PermissionDeniedError, ValidationError
from lab_tracker.models import (
    AcceptanceMode,
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeOperationStatus,
    GraphChangeSetStatus,
    GraphDraftSemanticType,
    ReviewEmailDeliveryStatus,
)
from lab_tracker.services.graph_draft_commit import TransactionalDraftCommitCoordinator
from lab_tracker.services.graph_draft_delegation import (
    DELEGATED_CURATION_ERROR_KEY,
    DELEGATED_CURATION_PACKET_KEY,
)
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from lab_tracker.sqlalchemy_repository_parts.graph_drafts import operation_to_model
from tests.graph_drafts.context_helpers import request_api
from tests.support.drafts import (
    capture_phone_note,
    create_draft_question,
    create_project,
    project_note_question,
    stage_note,
)
from tests.support.drafts_delegation import (
    curation_patch,
    draft_for_note,
    grant_curation,
    operations_by_semantic,
    question_operation,
    read_draft,
)
from tests.support.drafts_patches import link_note_operation
from tests.support.drafts_providers import FakeBatchDraftClient


def test_drafting_pass_runs_once_even_if_a_person_reopens_its_accept(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    grant_curation(client, admin_auth_headers, project_id, "organize")
    patch = curation_patch(
        question_operation(project_id), link_note_operation(note_id, question_id)
    )
    draft = draft_for_note(client, admin_auth_headers, note_id, patch)
    change_set_id = draft["change_set_id"]
    link = operations_by_semantic(draft)["link_note_to_question"]
    assert link["acceptance_mode"] == "auto_accepted"
    reopened = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{link['operation_id']}",
        json={"status": "proposed"},
        headers=admin_auth_headers,
    )
    assert reopened.status_code == 200, reopened.text

    again = draft_for_note(client, admin_auth_headers, note_id, patch)

    assert again["change_set_id"] == change_set_id
    link = operations_by_semantic(again)["link_note_to_question"]
    assert link["status"] == "proposed"
    assert link["acceptance_mode"] is None


def test_drafting_pass_runs_in_the_background_worker(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    grant_curation(client, admin_auth_headers, project_id, "organize")
    client.app.state.settings.graph_draft_background_enabled = True
    fake_client = FakeBatchDraftClient(curation_patch(link_note_operation(note_id, question_id)))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    queued = client.post(
        "/batches/run-now", json={"project_id": project_id}, headers=admin_auth_headers
    )
    assert queued.status_code == 201, queued.text
    assert queued.json()["data"]["status"] == "pending"

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
            surface="background",
        )
        run = api.process_next_graph_draft_batch_run(
            draft_client_factory=client.app.state.graph_draft_client_factory,
            app_settings=client.app.state.settings,
            actor=system_auth_context(),
        )
    assert run is not None and run.change_set_id is not None
    assert run.status.value == "ready"
    draft = read_draft(client, admin_auth_headers, str(run.change_set_id))
    assert draft["status"] == "committed"
    assert draft["operations"][0]["acceptance_mode"] == "auto_accepted"
    assert draft["context_packet"][DELEGATED_CURATION_PACKET_KEY]["committed"] is True


def test_drafting_pass_never_touches_a_draft_a_person_has_started(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    patch = curation_patch(
        link_note_operation(note_id, question_id), question_operation(project_id)
    )
    draft = draft_for_note(client, admin_auth_headers, note_id, patch)
    change_set_id = draft["change_set_id"]
    operations = operations_by_semantic(draft)
    rejected = client.patch(
        f"/graph-drafts/{change_set_id}/operations/"
        f"{operations['suggest_new_question']['operation_id']}",
        json={"status": "rejected"},
        headers=admin_auth_headers,
    )
    assert rejected.status_code == 200, rejected.text
    grant_curation(client, admin_auth_headers, project_id, "full")

    # Re-requesting the same draft returns the existing one; the pass leaves it alone.
    again = draft_for_note(client, admin_auth_headers, note_id, patch)
    assert again["change_set_id"] == change_set_id
    assert again["status"] == "ready"
    assert DELEGATED_CURATION_PACKET_KEY not in again["context_packet"]
    operations = operations_by_semantic(again)
    assert operations["link_note_to_question"]["status"] == "proposed"
    assert operations["link_note_to_question"]["acceptance_mode"] is None
    assert operations["suggest_new_question"]["status"] == "rejected"


def test_drafting_pass_attributes_applied_records_to_the_granting_owner(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    granted = grant_curation(client, admin_auth_headers, project_id, "full")

    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )

    assert draft["status"] == "committed"
    assert draft["committed_by"] == granted["delegated_curation_granted_by"]
    new_question_id = operations_by_semantic(draft)["suggest_new_question"]["result_entity_id"]
    created = client.get(f"/questions/{new_question_id}", headers=admin_auth_headers).json()["data"]
    assert created["origin"] == "ai_suggested"
    assert created["created_by"] == granted["delegated_curation_granted_by"]
    assert created["change_set_id"] == draft["change_set_id"]


def test_drafting_pass_is_one_unit_outside_a_request(
    client: TestClient, admin_auth_headers: dict[str, str], monkeypatch
) -> None:
    """In the background worker's context a failed commit takes its accepts with it."""
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    grant_curation(client, admin_auth_headers, project_id, "organize")
    me = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]

    def refuse(self, change_set_id, *, message, actor=None):
        raise ValidationError("the applier refused this one")

    monkeypatch.setattr(TransactionalDraftCommitCoordinator, "commit_graph_change_set", refuse)
    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
            surface="background",
        )
        run = api.run_graph_draft_batch_for_project(
            UUID(project_id),
            draft_client=FakeBatchDraftClient(
                curation_patch(link_note_operation(note_id, question_id))
            ),
            actor=AuthContext(user_id=UUID(me), role=Role.ADMIN),
        )
        assert run.change_set_id is not None

    draft = read_draft(client, admin_auth_headers, str(run.change_set_id))
    assert draft["status"] == "ready"
    assert draft["error_metadata"][DELEGATED_CURATION_ERROR_KEY]["message"] == (
        "the applier refused this one"
    )
    assert draft["operations"][0]["status"] == "proposed"
    assert draft["operations"][0]["acceptance_mode"] is None
    assert DELEGATED_CURATION_PACKET_KEY not in draft["context_packet"]


def test_review_email_is_dropped_for_a_draft_the_pass_committed(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    client.app.state.settings.review_email_enabled = True
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    me = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]
    configured = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={
            "enabled": True,
            "email_notifications_enabled": True,
            "notification_email": "reviewer@example.org",
        },
        headers=admin_auth_headers,
    )
    assert configured.status_code == 200, configured.text
    grant_curation(client, admin_auth_headers, project_id, "organize")

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        run = api.run_graph_draft_batch_for_project(
            UUID(project_id),
            draft_client=FakeBatchDraftClient(
                curation_patch(link_note_operation(note_id, question_id))
            ),
            actor=AuthContext(user_id=UUID(me), role=Role.ADMIN),
            review_assignee=me,
            review_assignee_user_id=UUID(me),
        )
        assert run.change_set_id is not None
        assert api.get_graph_change_set(run.change_set_id).status is GraphChangeSetStatus.COMMITTED
        [queued] = api.review_emails.list()
        assert queued.change_set_id == run.change_set_id
        assert queued.status is ReviewEmailDeliveryStatus.PENDING

        # Nothing is left to review, so the cue is cancelled at send time, not sent.
        assert api.review_emails.claim_next(lease_seconds=60) is None
        [dropped] = api.review_emails.list()
        assert dropped.status is ReviewEmailDeliveryStatus.FAILED
        assert "no longer waiting" in (dropped.last_error or "")


def test_a_person_never_records_auto_accepted(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, _question_id = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client, admin_auth_headers, note_id, curation_patch(question_operation(project_id))
    )
    operation = draft["operations"][0]
    with request_api(client) as api, pytest.raises(ValidationError, match="auto_accepted"):
        api.update_graph_change_operation(
            UUID(draft["change_set_id"]),
            UUID(operation["operation_id"]),
            status=GraphChangeOperationStatus.ACCEPTED,
            acceptance_mode=AcceptanceMode.AUTO_ACCEPTED,
            actor=AuthContext(user_id=uuid4(), role=Role.ADMIN),
        )


def test_repository_persists_auto_accepted() -> None:
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=uuid4(),
        sequence=0,
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.NOTE,
        semantic_type=GraphDraftSemanticType.LINK_NOTE_TO_QUESTION,
        status=GraphChangeOperationStatus.ACCEPTED,
        acceptance_mode=AcceptanceMode.AUTO_ACCEPTED,
    )
    assert operation_to_model(operation).acceptance_mode == "auto_accepted"


def test_system_actor_acts_only_within_the_grant(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )
    change_set_id = UUID(draft["change_set_id"])
    with request_api(client) as api, pytest.raises(PermissionDeniedError):
        api.bulk_accept_graph_change_operations(change_set_id, actor=system_auth_context())

    grant_curation(client, admin_auth_headers, project_id, "organize")
    with request_api(client) as api:
        change_set = api.bulk_accept_graph_change_operations(
            change_set_id, actor=system_auth_context()
        )
        by_type = {op.semantic_type: op for op in change_set.operations}
        assert by_type[GraphDraftSemanticType.LINK_NOTE_TO_QUESTION].acceptance_mode == (
            AcceptanceMode.AUTO_ACCEPTED
        )
        assert by_type[GraphDraftSemanticType.SUGGEST_NEW_QUESTION].status == (
            GraphChangeOperationStatus.PROPOSED
        )
        with pytest.raises(PermissionDeniedError, match="still need a person"):
            api.commit_graph_change_set(change_set_id, message="auto", actor=system_auth_context())

    grant_curation(client, admin_auth_headers, project_id, "full")
    with request_api(client) as api:
        api.bulk_accept_graph_change_operations(change_set_id, actor=system_auth_context())
        committed = api.commit_graph_change_set(
            change_set_id, message="auto", actor=system_auth_context()
        )
        assert committed.status == GraphChangeSetStatus.COMMITTED
        assert {op.acceptance_mode for op in committed.operations} == {AcceptanceMode.AUTO_ACCEPTED}


def _run_now(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    fake_client = FakeBatchDraftClient(patch)
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    response = client.post("/batches/run-now", json={"project_id": project_id}, headers=headers)
    assert response.status_code == 201, response.text
    assert fake_client.closed is True
    return response.json()["data"]


def test_drafting_pass_commits_a_fully_organizational_batch(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    granted = grant_curation(client, admin_auth_headers, project_id, "organize")

    run = _run_now(
        client,
        admin_auth_headers,
        project_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )

    assert run["status"] == "ready"
    draft = read_draft(client, admin_auth_headers, run["change_set_id"])
    assert draft["status"] == "committed"
    assert draft["commit_message"].startswith("Delegated curation (organize): applied 1 proposal")
    # The pass acts under the owner's grant, so the owner is the person of record
    # and the auto_accepted label is what says nobody looked.
    assert draft["committed_by"] == granted["delegated_curation_granted_by"]
    operation = draft["operations"][0]
    assert operation["status"] == "applied"
    assert operation["acceptance_mode"] == "auto_accepted"
    assert operation["accepted_by"] == granted["delegated_curation_granted_by"]
    assert operation["accepted_by_user_id"] == granted["delegated_curation_granted_by"]
    packet = draft["context_packet"][DELEGATED_CURATION_PACKET_KEY]
    assert packet["policy"] == "organize"
    assert packet["granted_by"] == granted["delegated_curation_granted_by"]
    assert packet["committed"] is True
    assert packet["left_for_review"] == 0
    assert packet["accepted_operation_ids"] == [operation["operation_id"]]
    note = client.get(f"/notes/{note_id}", headers=admin_auth_headers).json()["data"]
    assert question_id in {target["entity_id"] for target in note["targets"]}
    # Nothing is left in the person's queue for this batch.
    queue = client.get(
        f"/batches?project_id={project_id}&mine=true&status=ready", headers=admin_auth_headers
    ).json()["data"]
    assert [item["change_set_id"] for item in queue] == []


def test_drafting_pass_pre_accepts_links_in_a_mixed_batch_and_leaves_it_for_review(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    grant_curation(client, admin_auth_headers, project_id, "organize")

    run = _run_now(
        client,
        admin_auth_headers,
        project_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )

    assert run["status"] == "ready"
    draft = read_draft(client, admin_auth_headers, run["change_set_id"])
    assert draft["status"] == "ready"
    operations = operations_by_semantic(draft)
    assert operations["link_note_to_question"]["status"] == "accepted"
    assert operations["link_note_to_question"]["acceptance_mode"] == "auto_accepted"
    assert operations["suggest_new_question"]["status"] == "proposed"
    packet = draft["context_packet"][DELEGATED_CURATION_PACKET_KEY]
    assert packet["committed"] is False
    assert packet["left_for_review"] == 1
    queue = client.get(
        f"/batches?project_id={project_id}&mine=true&status=ready", headers=admin_auth_headers
    ).json()["data"]
    assert [item["change_set_id"] for item in queue] == [run["change_set_id"]]


def test_drafting_pass_applies_full_grant_to_note_scoped_drafts(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    grant_curation(client, admin_auth_headers, project_id, "full")

    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )

    assert draft["status"] == "committed"
    assert {op["acceptance_mode"] for op in draft["operations"]} == {"auto_accepted"}
    assert {op["status"] for op in draft["operations"]} == {"applied"}
    assert draft["context_packet"][DELEGATED_CURATION_PACKET_KEY]["committed"] is True


def test_drafting_pass_leaves_clarification_requests_for_a_person(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    grant_curation(client, admin_auth_headers, project_id, "full")
    clarification = {
        "client_ref": "ask1",
        "op": "create",
        "entity_type": "note",
        "semantic_type": "request_clarification",
        "target_entity_id": None,
        "payload_json": json.dumps(
            {
                "project_id": project_id,
                "raw_content": "Which rig was this?",
                "targets": [{"entity_type": "question", "entity_id": question_id}],
            }
        ),
        "rationale": "The capture names no rig.",
        "confidence": 0.5,
        "source_refs": [],
    }

    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(link_note_operation(note_id, question_id), clarification),
    )

    assert draft["status"] == "ready"
    operations = operations_by_semantic(draft)
    assert operations["link_note_to_question"]["acceptance_mode"] == "auto_accepted"
    assert operations["request_clarification"]["status"] == "proposed"


def test_drafting_pass_commits_a_batch_whose_only_extra_is_a_capture_setup_tip(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_ids = [
        capture_phone_note(client, admin_auth_headers, project_id, f"Rig 2 Fly {index}")
        for index in range(3)
    ]
    grant_curation(client, admin_auth_headers, project_id, "full")
    tip = {
        "candidate_id": "sessionless_app_captures",
        "note_ids": note_ids,
        "explanation": "These phone notes named no session.",
    }

    run = _run_now(
        client,
        admin_auth_headers,
        project_id,
        {**curation_patch(link_note_operation(note_ids[0], question_id)), RESPONSE_FIELD: [tip]},
    )

    # A tip is not a proposal: it neither blocks nor triggers the delegated commit.
    assert run["status"] == "ready"
    draft = read_draft(client, admin_auth_headers, run["change_set_id"])
    assert draft["status"] == "committed"
    assert [operation["acceptance_mode"] for operation in draft["operations"]] == ["auto_accepted"]
    assert draft["context_packet"][DELEGATED_CURATION_PACKET_KEY]["committed"] is True
    recorded = draft["context_packet"][RESULT_PACKET_KEY]
    assert [item["recommendation_id"] for item in recorded["recommendations"]] == [
        "sessionless_app_captures"
    ]
    assert recorded["recommendations"][0]["explanation"] == tip["explanation"]


def test_drafting_pass_does_nothing_when_delegation_is_off(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")

    run = _run_now(
        client,
        admin_auth_headers,
        project_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )

    draft = read_draft(client, admin_auth_headers, run["change_set_id"])
    assert draft["status"] == "ready"
    assert draft["operations"][0]["status"] == "proposed"
    assert DELEGATED_CURATION_PACKET_KEY not in draft["context_packet"]


def test_drafting_pass_records_a_failed_commit_and_leaves_the_draft_for_a_person(
    client: TestClient, admin_auth_headers: dict[str, str], monkeypatch
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question_id = create_draft_question(client, admin_auth_headers, project_id)
    note_id = stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    grant_curation(client, admin_auth_headers, project_id, "organize")

    def refuse(self, change_set_id, *, message, actor=None):
        raise ValidationError("the applier refused this one")

    monkeypatch.setattr(TransactionalDraftCommitCoordinator, "commit_graph_change_set", refuse)

    run = _run_now(
        client,
        admin_auth_headers,
        project_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )

    assert run["status"] == "ready"
    draft = read_draft(client, admin_auth_headers, run["change_set_id"])
    assert draft["status"] == "ready"
    failure = draft["error_metadata"][DELEGATED_CURATION_ERROR_KEY]
    assert failure["message"] == "the applier refused this one"
    assert failure["policy"] == "organize"
    # The pass is one unit: its accept is rolled back with the failed commit,
    # so the person reviews the proposal exactly as the model left it.
    assert draft["operations"][0]["status"] == "proposed"
    assert draft["operations"][0]["acceptance_mode"] is None
    monkeypatch.undo()
    committed = client.post(
        f"/graph-drafts/{run['change_set_id']}/accept-all", headers=admin_auth_headers
    )
    assert committed.status_code == 200, committed.text
    committed = client.post(
        f"/graph-drafts/{run['change_set_id']}/commit",
        json={"message": "person"},
        headers=admin_auth_headers,
    )
    assert committed.status_code == 200, committed.text
    # The failed pass stays on the record: the person, not the pass, applied this draft.
    assert committed.json()["data"]["error_metadata"][DELEGATED_CURATION_ERROR_KEY] == failure
