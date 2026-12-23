from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from lab_tracker.auth import Role
from lab_tracker.db_models import (
    GraphChangeSetModel,
    GraphDraftBatchRunModel,
)
from lab_tracker.models import (
    GraphChangeSetStatus,
)
from lab_tracker.sqlalchemy_repository_parts.repository import SQLAlchemyLabTrackerRepository
from tests.graph_drafts.context_helpers import api_datetime
from tests.support.accounts import register_test_user
from tests.support.drafts import create_project, stage_note
from tests.support.drafts_patches import batch_patch
from tests.support.drafts_providers import FakeBatchDraftClient


def _register_project_member(
    client: TestClient,
    *,
    owner_headers: dict[str, str],
    project_id: str,
    role: str,
    global_role: Role,
) -> dict[str, str]:
    member = register_test_user(client, role=global_role, username_prefix=f"member-{role}")
    added = client.post(
        f"/projects/{project_id}/members",
        json={"username": member.username, "role": role},
        headers=owner_headers,
    )
    assert added.status_code == 201
    return member.headers


def test_contributor_can_schedule_and_run_project_batch(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    contributor_headers = _register_project_member(
        client,
        owner_headers=admin_auth_headers,
        project_id=project_id,
        role="contributor",
        global_role=Role.EDITOR,
    )

    # A contributor may configure their own project's batch cadence (schedule).
    settings = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"enabled": True, "run_at_local_time": "06:00"},
        headers=contributor_headers,
    )
    assert settings.status_code == 200
    assert settings.json()["data"]["enabled"] is True
    assert settings.json()["data"]["run_at_local_time"] == "06:00"

    # A contributor may run their own project's batch now.
    stage_note(client, contributor_headers, project_id, "Contributor captured a staged note.")
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client
    run = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=contributor_headers,
    )
    assert run.status_code == 201
    assert run.json()["data"]["status"] == "ready"


def test_manual_runs_keep_notes_cursors_and_dedup_scoped_to_each_reviewer(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    first = register_test_user(client, role=Role.EDITOR)
    second = register_test_user(client, role=Role.EDITOR)
    for user_id in (first.user_id, second.user_id):
        added = client.post(
            f"/projects/{project_id}/members",
            json={"user_id": user_id, "role": "contributor"},
            headers=admin_auth_headers,
        )
        assert added.status_code == 201

    first_note = stage_note(client, first.headers, project_id, "First user's earlier note.")
    second_note = stage_note(client, second.headers, project_id, "Second user's earlier note.")
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    first_response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=first.headers,
    )
    second_response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=second.headers,
    )

    assert first_response.status_code == 201
    assert second_response.status_code == 201
    first_run = first_response.json()["data"]
    second_run = second_response.json()["data"]
    assert first_run["source_note_ids"] == [first_note]
    assert second_run["source_note_ids"] == [second_note]
    assert first_run["review_assignee_user_id"] == first.user_id
    assert second_run["review_assignee_user_id"] == second.user_id
    assert first_run["review_assignee"] == first.user_id
    assert second_run["review_assignee"] == second.user_id
    first_draft = client.get(
        f"/batches/{first_run['change_set_id']}",
        headers=first.headers,
    )
    second_draft = client.get(
        f"/batches/{second_run['change_set_id']}",
        headers=second.headers,
    )
    assert first_draft.status_code == 200
    assert second_draft.status_code == 200
    assert first_draft.json()["data"]["review_assignee_user_id"] == first.user_id
    assert second_draft.json()["data"]["review_assignee_user_id"] == second.user_id

    # Interleave another pair after both cursors have advanced. Running the
    # second reviewer first must not consume or hide the first reviewer's note.
    later_first_note = stage_note(client, first.headers, project_id, "First user's later note.")
    later_second_note = stage_note(client, second.headers, project_id, "Second user's later note.")
    later_second = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=second.headers,
    )
    later_first = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=first.headers,
    )
    assert later_second.status_code == 201
    assert later_first.status_code == 201
    assert later_second.json()["data"]["source_note_ids"] == [later_second_note]
    assert later_first.json()["data"]["source_note_ids"] == [later_first_note]

    # A query with no reviewer is the legacy unassigned bucket, not a wildcard
    # over both reviewers' successful runs or source-note dedup records.
    with client.app.state.db_session_factory() as session:
        repository = SQLAlchemyLabTrackerRepository(session)
        assert repository.latest_successful_graph_draft_batch_run(UUID(project_id)) is None
        assert (
            repository.successful_graph_draft_batch_source_note_ids_at_window_end(
                UUID(project_id),
                api_datetime(first_run["window_end"]),
            )
            == set()
        )
        assert (
            repository.latest_successful_graph_draft_batch_run(
                UUID(project_id),
                review_assignee_user_id=UUID(first.user_id),
            )
            is not None
        )
        assert (
            repository.latest_successful_graph_draft_batch_run(
                UUID(project_id),
                review_assignee_user_id=UUID(second.user_id),
            )
            is not None
        )


def test_personal_views_honor_reassignment_before_creator_fallback(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    creator = register_test_user(client, role=Role.EDITOR)
    assignee = register_test_user(client, role=Role.EDITOR)
    for user_id in (creator.user_id, assignee.user_id):
        added = client.post(
            f"/projects/{project_id}/members",
            json={"user_id": user_id, "role": "contributor"},
            headers=admin_auth_headers,
        )
        assert added.status_code == 201
    stage_note(client, creator.headers, project_id, "A review that will be reassigned.")
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(project_id)
    )
    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=creator.headers,
    )
    assert response.status_code == 201
    run = response.json()["data"]

    with client.app.state.db_session_factory() as session:
        run_row = session.get(GraphDraftBatchRunModel, run["run_id"])
        change_set_row = session.get(GraphChangeSetModel, run["change_set_id"])
        assert run_row is not None
        assert change_set_row is not None
        assert str(run_row.created_by_user_id) == creator.user_id
        assert str(change_set_row.created_by_user_id) == creator.user_id
        run_row.review_assignee = assignee.user_id
        run_row.review_assignee_user_id = assignee.user_id
        change_set_row.review_assignee = assignee.user_id
        change_set_row.review_assignee_user_id = assignee.user_id
        session.commit()

    creator_queue = client.get("/batches?mine=true", headers=creator.headers)
    assignee_queue = client.get("/batches?mine=true", headers=assignee.headers)
    creator_runs = client.get("/batches/runs?mine=true", headers=creator.headers)
    assignee_runs = client.get("/batches/runs?mine=true", headers=assignee.headers)
    assert creator_queue.json()["data"] == []
    assert creator_runs.json()["data"] == []
    assert [item["change_set_id"] for item in assignee_queue.json()["data"]] == [
        run["change_set_id"]
    ]
    assert [item["run_id"] for item in assignee_runs.json()["data"]] == [run["run_id"]]


def test_legacy_unassigned_reviews_are_owner_oversight_not_personal_work(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    contributor = register_test_user(
        client,
        role=Role.EDITOR,
    )
    added = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": contributor.user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert added.status_code == 201
    stage_note(client, admin_auth_headers, project_id, "Legacy scheduled review content.")
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(project_id)
    )
    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert response.status_code == 201
    run = response.json()["data"]

    with client.app.state.db_session_factory() as session:
        run_row = session.get(GraphDraftBatchRunModel, run["run_id"])
        change_set_row = session.get(GraphChangeSetModel, run["change_set_id"])
        assert run_row is not None
        assert change_set_row is not None
        run_row.review_assignee = None
        run_row.review_assignee_user_id = None
        change_set_row.review_assignee = None
        change_set_row.review_assignee_user_id = None
        session.commit()

    owner_personal = client.get("/batches?mine=true", headers=admin_auth_headers)
    owner_history = client.get("/batches/runs?mine=true", headers=admin_auth_headers)
    contributor_personal = client.get(
        "/batches?mine=true",
        headers=contributor.headers,
    )
    owner_oversight = client.get(
        f"/batches?unassigned_oversight=true&project_id={project_id}",
        headers=admin_auth_headers,
    )
    contributor_project_oversight = client.get(
        f"/batches?unassigned_oversight=true&project_id={project_id}",
        headers=contributor.headers,
    )
    contributor_all_oversight = client.get(
        "/batches?unassigned_oversight=true",
        headers=contributor.headers,
    )

    assert owner_personal.json()["data"] == []
    assert owner_history.json()["data"] == []
    assert contributor_personal.json()["data"] == []
    assert [item["change_set_id"] for item in owner_oversight.json()["data"]] == [
        run["change_set_id"]
    ]
    assert contributor_project_oversight.status_code == 403
    assert contributor_all_oversight.status_code == 200
    assert contributor_all_oversight.json()["data"] == []

    with client.app.state.db_session_factory() as session:
        change_set_row = session.get(GraphChangeSetModel, run["change_set_id"])
        assert change_set_row is not None
        change_set_row.status = GraphChangeSetStatus.CHANGES_REQUESTED.value
        session.commit()
    changes_requested = client.get(
        "/batches?unassigned_oversight=true&status=changes_requested",
        headers=admin_auth_headers,
    )
    assert [item["change_set_id"] for item in changes_requested.json()["data"]] == [
        run["change_set_id"]
    ]
    assert (
        client.get(
            "/batches?mine=true&unassigned_oversight=true",
            headers=admin_auth_headers,
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/batches?needs_commit=true&unassigned_oversight=true",
            headers=admin_auth_headers,
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/batches?unassigned_oversight=true&status=submitted",
            headers=admin_auth_headers,
        ).status_code
        == 422
    )


def test_project_owner_can_recover_but_not_hijack_legacy_batch_review(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    project_owner_headers = _register_project_member(
        client,
        owner_headers=admin_auth_headers,
        project_id=project_id,
        role="owner",
        global_role=Role.VIEWER,
    )
    stage_note(client, admin_auth_headers, project_id, "Legacy owner recovery content.")
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(project_id)
    )
    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert response.status_code == 201
    run = response.json()["data"]
    draft = client.get(
        f"/batches/{run['change_set_id']}",
        headers=project_owner_headers,
    ).json()["data"]
    operation = draft["operations"][0]
    revised_payload = {
        **operation["payload"],
        "text": "Does the recovered legacy batch support this revised question?",
    }

    assigned_edit = client.patch(
        (f"/graph-drafts/{run['change_set_id']}/operations/{operation['operation_id']}"),
        json={"payload": revised_payload},
        headers=project_owner_headers,
    )
    assert assigned_edit.status_code == 422

    with client.app.state.db_session_factory() as session:
        run_row = session.get(GraphDraftBatchRunModel, run["run_id"])
        change_set_row = session.get(GraphChangeSetModel, run["change_set_id"])
        assert run_row is not None
        assert change_set_row is not None
        run_row.review_assignee = None
        run_row.review_assignee_user_id = None
        change_set_row.review_assignee = None
        change_set_row.review_assignee_user_id = None
        session.commit()

    revised = client.patch(
        (f"/graph-drafts/{run['change_set_id']}/operations/{operation['operation_id']}"),
        json={"payload": revised_payload},
        headers=project_owner_headers,
    )
    accepted = client.post(
        f"/graph-drafts/{run['change_set_id']}/accept-all",
        headers=project_owner_headers,
    )
    submitted = client.post(
        f"/graph-drafts/{run['change_set_id']}/submit",
        headers=project_owner_headers,
    )

    assert revised.status_code == 200
    assert revised.json()["data"]["operations"][0]["payload"] == revised_payload
    assert accepted.status_code == 200
    assert accepted.json()["data"]["operations"][0]["status"] == "accepted"
    assert submitted.status_code == 200
    assert submitted.json()["data"]["status"] == "submitted"


def test_personal_daily_review_views_are_separate_from_project_oversight(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    first_project_id = create_project(client, admin_auth_headers)
    second_project_id = create_project(client, admin_auth_headers)
    first = register_test_user(client, role=Role.EDITOR)
    second = register_test_user(client, role=Role.EDITOR)
    for project_id, user_id in (
        (first_project_id, first.user_id),
        (first_project_id, second.user_id),
        (second_project_id, first.user_id),
    ):
        added = client.post(
            f"/projects/{project_id}/members",
            json={"user_id": user_id, "role": "contributor"},
            headers=admin_auth_headers,
        )
        assert added.status_code == 201

    stage_note(client, first.headers, first_project_id, "First reviewer's project-one note.")
    stage_note(client, second.headers, first_project_id, "Second reviewer's project-one note.")
    stage_note(client, first.headers, second_project_id, "First reviewer's project-two note.")
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(first_project_id)
    )
    first_project_response = client.post(
        "/batches/run-now",
        json={"project_id": first_project_id},
        headers=first.headers,
    )
    second_user_response = client.post(
        "/batches/run-now",
        json={"project_id": first_project_id},
        headers=second.headers,
    )
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(second_project_id)
    )
    second_project_response = client.post(
        "/batches/run-now",
        json={"project_id": second_project_id},
        headers=first.headers,
    )
    assert first_project_response.status_code == 201
    assert second_user_response.status_code == 201
    assert second_project_response.status_code == 201
    first_project_run = first_project_response.json()["data"]
    second_user_run = second_user_response.json()["data"]
    second_project_run = second_project_response.json()["data"]

    first_queue = client.get("/batches?mine=true", headers=first.headers)
    filtered_queue = client.get(
        f"/batches?mine=true&project_id={first_project_id}",
        headers=first.headers,
    )
    second_queue = client.get("/batches?mine=true", headers=second.headers)
    first_history = client.get("/batches/runs?mine=true", headers=first.headers)
    assert first_queue.status_code == 200
    assert filtered_queue.status_code == 200
    assert second_queue.status_code == 200
    assert first_history.status_code == 200
    assert {item["change_set_id"] for item in first_queue.json()["data"]} == {
        first_project_run["change_set_id"],
        second_project_run["change_set_id"],
    }
    assert [item["change_set_id"] for item in filtered_queue.json()["data"]] == [
        first_project_run["change_set_id"]
    ]
    assert [item["change_set_id"] for item in second_queue.json()["data"]] == [
        second_user_run["change_set_id"]
    ]
    assert {item["run_id"] for item in first_history.json()["data"]} == {
        first_project_run["run_id"],
        second_project_run["run_id"],
    }

    first_draft = client.get(
        f"/batches/{first_project_run['change_set_id']}",
        headers=first.headers,
    ).json()["data"]
    operation = first_draft["operations"][0]
    accepted = client.patch(
        "/graph-drafts/"
        f"{first_project_run['change_set_id']}/operations/{operation['operation_id']}",
        json={"payload": operation["payload"], "status": "accepted"},
        headers=first.headers,
    )
    assert accepted.status_code == 200
    submitted = client.post(
        f"/graph-drafts/{first_project_run['change_set_id']}/submit",
        headers=first.headers,
    )
    assert submitted.status_code == 200

    actionable = client.get(
        f"/batches?mine=true&project_id={first_project_id}",
        headers=first.headers,
    )
    waiting = client.get(
        f"/batches?mine=true&status=submitted&project_id={first_project_id}",
        headers=first.headers,
    )
    contributor_oversight = client.get(
        f"/batches?needs_commit=true&project_id={first_project_id}",
        headers=first.headers,
    )
    owner_oversight = client.get(
        f"/batches?needs_commit=true&project_id={first_project_id}",
        headers=admin_auth_headers,
    )
    complete_project_queue = client.get(
        f"/batches?project_id={first_project_id}",
        headers=admin_auth_headers,
    )
    assert actionable.json()["data"] == []
    assert [item["change_set_id"] for item in waiting.json()["data"]] == [
        first_project_run["change_set_id"]
    ]
    assert contributor_oversight.json()["data"] == []
    assert [item["change_set_id"] for item in owner_oversight.json()["data"]] == [
        first_project_run["change_set_id"]
    ]
    assert {item["change_set_id"] for item in complete_project_queue.json()["data"]} == {
        first_project_run["change_set_id"],
        second_user_run["change_set_id"],
    }
    assert (
        client.get(
            "/batches?mine=true&needs_commit=true",
            headers=admin_auth_headers,
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/batches?needs_commit=true&status=ready",
            headers=admin_auth_headers,
        ).status_code
        == 422
    )


def test_per_user_batch_notification_address_is_private_to_user_and_owner(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    client.app.state.settings.review_email_enabled = True
    project_id = create_project(client, admin_auth_headers)
    first_headers = _register_project_member(
        client,
        owner_headers=admin_auth_headers,
        project_id=project_id,
        role="contributor",
        global_role=Role.EDITOR,
    )
    second_headers = _register_project_member(
        client,
        owner_headers=admin_auth_headers,
        project_id=project_id,
        role="contributor",
        global_role=Role.EDITOR,
    )
    first_user_id = client.get("/auth/me", headers=first_headers).json()["data"]["user_id"]

    configured = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={
            "email_notifications_enabled": True,
            "notification_email": "first.reviewer@example.org",
        },
        headers=first_headers,
    )
    assert configured.status_code == 200
    assert configured.json()["data"]["review_email_available"] is True

    own = client.get(
        f"/projects/{project_id}/graph-draft-batch-settings",
        headers=first_headers,
    )
    assert own.status_code == 200
    assert own.json()["data"]["notification_email"] == "first.reviewer@example.org"

    other = client.get(
        f"/projects/{project_id}/graph-draft-batch-settings",
        params={"user_id": first_user_id},
        headers=second_headers,
    )
    assert other.status_code == 403

    owner = client.get(
        f"/projects/{project_id}/graph-draft-batch-settings",
        params={"user_id": first_user_id},
        headers=admin_auth_headers,
    )
    assert owner.status_code == 200
    assert owner.json()["data"]["notification_email"] == "first.reviewer@example.org"


def test_viewer_cannot_schedule_or_run_project_batch(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    viewer_headers = _register_project_member(
        client,
        owner_headers=admin_auth_headers,
        project_id=project_id,
        role="viewer",
        global_role=Role.VIEWER,
    )

    settings = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"enabled": True},
        headers=viewer_headers,
    )
    assert settings.status_code == 403

    run = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=viewer_headers,
    )
    assert run.status_code == 403


def test_batch_draft_packet_is_reviewer_scoped_to_the_run_assignee(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    first = register_test_user(client, role=Role.EDITOR)
    second = register_test_user(client, role=Role.EDITOR)
    for user_id in (first.user_id, second.user_id):
        added = client.post(
            f"/projects/{project_id}/members",
            json={"user_id": user_id, "role": "contributor"},
            headers=admin_auth_headers,
        )
        assert added.status_code == 201
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    def run_now(headers: dict[str, str]) -> dict[str, Any]:
        response = client.post("/batches/run-now", json={"project_id": project_id}, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()["data"]

    def review_memory(change_set_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        stored = client.get(f"/graph-drafts/{change_set_id}", headers=admin_auth_headers)
        assert stored.status_code == 200, stored.text
        packet = stored.json()["data"]["context_packet"]
        return packet["review_memory"], packet["context_summary"]

    stage_note(client, first.headers, project_id, "First user's earlier note.")
    stage_note(client, second.headers, project_id, "Second user's earlier note.")
    first_run = run_now(first.headers)
    second_run = run_now(second.headers)
    assert first_run["review_assignee_user_id"] == first.user_id
    assert second_run["review_assignee_user_id"] == second.user_id
    first_memory, _ = review_memory(first_run["change_set_id"])
    assert first_memory["reviewer_scoped"] is True
    assert first_memory["pending_proposals"] == []

    stage_note(client, first.headers, project_id, "First user's later note.")
    stage_note(client, second.headers, project_id, "Second user's later note.")
    later_first = run_now(first.headers)
    later_second = run_now(second.headers)

    memory, summary = review_memory(later_first["change_set_id"])
    assert memory["reviewer_scoped"] is True
    assert memory["reviewer_user_id"] == first.user_id
    assert [item["change_set_id"] for item in memory["pending_proposals"]] == [
        first_run["change_set_id"]
    ]
    assert memory["pending_proposals"][0]["semantic_type"] == "suggest_new_question"
    assert memory["pending_proposals"][0]["entity_type"] == "question"
    assert (
        memory["pending_proposals"][0]["target"] == "Do pooled notes support a merged observation?"
    )
    assert memory["recent_rejections"] == []
    assert [item["change_set_id"] for item in memory["recent_draft_context"]] == [
        first_run["change_set_id"]
    ]
    assert summary["review_memory"] == {
        "reviewer_scoped": True,
        "pending_proposals": 1,
        "recent_rejections": 0,
        "recent_draft_context": 1,
        "pending_proposals_truncated": False,
    }
    assert summary["counts"]["pending_proposals"] == 1
    assert "review memory not reviewer-scoped" not in summary["warnings"]

    other_memory, _ = review_memory(later_second["change_set_id"])
    assert other_memory["reviewer_user_id"] == second.user_id
    assert [item["change_set_id"] for item in other_memory["pending_proposals"]] == [
        second_run["change_set_id"]
    ]
    assert [item["change_set_id"] for item in other_memory["recent_draft_context"]] == [
        second_run["change_set_id"]
    ]
    # The model saw the same reviewer-scoped memory the packet persisted.
    sent = fake_client.calls[-1]["batch_context"]["review_memory"]
    assert sent == other_memory
