from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.auth import AuthContext, Role
from lab_tracker.models import (
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeSet,
    GraphChangeSetStatus,
    GraphDraftSemanticType,
    utc_now,
)
from tests.support.accounts import register_test_user
from tests.support.api import repository_backed_api
from tests.support.drafts import create_project, read_draft_pages, stage_note
from tests.support.drafts_patches import batch_patch
from tests.support.drafts_providers import FakeBatchDraftClient


def test_revise_rejects_daily_review_batch_drafts_explicitly(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    """Batch drafts are reviewed per operation; whole-draft revision is unsupported."""
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    run = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    ).json()["data"]
    assert run["status"] == "ready"

    revised = client.post(
        f"/graph-drafts/{run['change_set_id']}/revise",
        data={"feedback": "Split this into two questions."},
        headers=admin_auth_headers,
    )

    assert revised.status_code == 422, revised.text
    assert "Daily Review batch drafts cannot be revised" in revised.json()["error"]["message"]
    assert len(fake_client.calls) == 1
    draft = client.get(f"/batches/{run['change_set_id']}", headers=admin_auth_headers)
    assert draft.json()["data"]["status"] == "ready"
    assert len(draft.json()["data"]["operations"]) == 1


def test_revise_checks_draft_access_before_revealing_the_draft_mode(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    """An outsider holding a batch id must not learn it is a Daily Review batch."""
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Gel photo A looked clean.")
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    run = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    ).json()["data"]
    outsider_headers = register_test_user(client, role=Role.EDITOR).headers

    revised = client.post(
        f"/graph-drafts/{run['change_set_id']}/revise",
        data={"feedback": "Split this into two questions."},
        headers=outsider_headers,
    )

    assert revised.status_code in {403, 404}, revised.text
    assert "Daily Review" not in revised.text


@pytest.fixture
def batch_runs(client: TestClient, admin_auth_headers: dict[str, str]) -> list[dict]:
    runs = []
    for index in range(3):
        project_id = create_project(client, admin_auth_headers)
        stage_note(client, admin_auth_headers, project_id, f"Observation {index}")
        client.app.state.graph_draft_client_factory = lambda settings, project_id=project_id: (
            FakeBatchDraftClient(batch_patch(project_id))
        )
        run = client.post(
            "/batches/run-now",
            json={"project_id": project_id},
            headers=admin_auth_headers,
        )
        assert run.status_code == 201, run.text
        runs.append(run.json()["data"])
    return runs


def test_run_history_distinguishes_skipped_ready_and_failed_batches(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    client.app.state.graph_draft_client_factory = lambda settings: FakeBatchDraftClient(
        batch_patch(project_id)
    )

    def run_now() -> dict:
        result = client.post(
            "/batches/run-now", json={"project_id": project_id}, headers=admin_auth_headers
        )
        assert result.is_success, result.text
        return result.json()["data"]

    skipped = run_now()
    assert skipped["status"] == "skipped"
    stage_note(client, admin_auth_headers, project_id, "Saved before the second run")
    ready = run_now()
    assert ready["status"] == "ready"
    for status, expected in [
        ("skipped", [skipped["run_id"]]),
        ("ready", [ready["run_id"]]),
        ("failed", []),
    ]:
        response = client.get(
            "/batches/runs",
            params={"project_id": project_id, "status": status},
            headers=admin_auth_headers,
        )
        assert response.status_code == 200, response.text
        assert [row["run_id"] for row in response.json()["data"]] == expected, status
        assert response.json()["meta"]["total"] == len(expected)


def test_batches_and_run_history_page_through_every_record_newest_first(
    client: TestClient, admin_auth_headers: dict[str, str], batch_runs: list[dict]
) -> None:
    runs = read_draft_pages(client, admin_auth_headers, "/batches/runs", total=3)
    assert [row["run_id"] for row in runs] == [run["run_id"] for run in reversed(batch_runs)]

    batches = read_draft_pages(client, admin_auth_headers, "/batches", total=3)
    assert [row["change_set_id"] for row in batches] == [
        run["change_set_id"] for run in reversed(batch_runs)
    ]
    for item in batches:
        assert "operations" not in item
        assert "context_packet" not in item
        assert item["operation_count"] == 1
        assert item["deferred_count"] == 0
        assert item["meeting_note_count"] == 0
        assert item["draft_mode"] == "graph_batch"

    project_id = batch_runs[1]["project_id"]
    scoped = client.get(f"/batches?project_id={project_id}", headers=admin_auth_headers).json()
    assert [item["project_id"] for item in scoped["data"]] == [project_id]
    assert scoped["meta"]["total"] == 1


@pytest.mark.usefixtures("batch_runs")
def test_batch_lists_paginate_in_sql_without_loading_operations(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """List views must cost O(page), not O(batch history across all projects)."""
    from lab_tracker.sqlalchemy_repository_parts.graph_batches import (
        SQLAlchemyGraphDraftBatchRunRepository,
    )
    from lab_tracker.sqlalchemy_repository_parts.graph_drafts import (
        SQLAlchemyGraphChangeSetRepository,
    )

    hydrated_rows: list[int] = []
    operation_loads: list[int] = []
    run_query_limits: list[int | None] = []
    original_from_rows = SQLAlchemyGraphChangeSetRepository._from_rows
    original_operations_for = SQLAlchemyGraphChangeSetRepository._operations_for
    original_run_query = SQLAlchemyGraphDraftBatchRunRepository.query

    def spy_from_rows(self, rows, **kwargs):  # noqa: ANN001, ANN003, ANN202
        hydrated_rows.append(len(rows))
        return original_from_rows(self, rows, **kwargs)

    def spy_operations_for(self, change_set_ids):  # noqa: ANN001, ANN202
        operation_loads.append(len(change_set_ids))
        return original_operations_for(self, change_set_ids)

    def spy_run_query(self, **kwargs):  # noqa: ANN001, ANN003, ANN202
        run_query_limits.append(kwargs.get("limit"))
        return original_run_query(self, **kwargs)

    monkeypatch.setattr(SQLAlchemyGraphChangeSetRepository, "_from_rows", spy_from_rows)
    monkeypatch.setattr(SQLAlchemyGraphChangeSetRepository, "_operations_for", spy_operations_for)
    monkeypatch.setattr(SQLAlchemyGraphDraftBatchRunRepository, "query", spy_run_query)

    listed = client.get("/batches?limit=2", headers=admin_auth_headers)

    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["meta"]["total"] == 3
    assert len(body["data"]) == 2
    assert hydrated_rows and max(hydrated_rows) <= 2
    assert operation_loads == []

    runs = client.get("/batches/runs?limit=1&offset=1", headers=admin_auth_headers)
    assert runs.status_code == 200, runs.text
    assert runs.json()["meta"]["total"] == 3
    assert len(runs.json()["data"]) == 1
    assert run_query_limits == [1]


def test_batch_list_summary_reports_deferred_count_without_loading_operations(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deferral tally is a per-page SQL read of stamps, never an operation load."""
    from lab_tracker.sqlalchemy_repository_parts.graph_drafts import (
        SQLAlchemyGraphChangeSetRepository,
    )

    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Observation to set aside for now.")
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(project_id)
    )
    run = client.post(
        "/batches/run-now", json={"project_id": project_id}, headers=admin_auth_headers
    )
    assert run.status_code == 201, run.text
    change_set_id = run.json()["data"]["change_set_id"]
    draft = client.get(f"/batches/{change_set_id}", headers=admin_auth_headers).json()["data"]
    operation = draft["operations"][0]
    deferred = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
        json={"deferred": True},
        headers=admin_auth_headers,
    )
    assert deferred.status_code == 200, deferred.text
    assert deferred.json()["data"]["deferred_count"] == 1

    operation_loads: list[int] = []
    original_operations_for = SQLAlchemyGraphChangeSetRepository._operations_for

    def spy_operations_for(self, change_set_ids):  # noqa: ANN001, ANN202
        operation_loads.append(len(change_set_ids))
        return original_operations_for(self, change_set_ids)

    monkeypatch.setattr(SQLAlchemyGraphChangeSetRepository, "_operations_for", spy_operations_for)

    listed = client.get(f"/batches?project_id={project_id}", headers=admin_auth_headers)

    assert listed.status_code == 200, listed.text
    (item,) = listed.json()["data"]
    assert item["change_set_id"] == change_set_id
    assert "operations" not in item
    assert item["operation_count"] == 1
    assert item["deferred_count"] == 1
    assert operation_loads == []


def test_all_negative_daily_review_leaves_personal_queue_as_rejected(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    """A reviewer who accepts nothing can finish: the submit closes the batch without an owner."""
    project_id = create_project(client, admin_auth_headers)
    reviewer = register_test_user(client, role=Role.EDITOR)
    added = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": reviewer.user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert added.status_code == 201
    note_id = stage_note(client, reviewer.headers, project_id, "Reviewer's staged observation.")
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(
        batch_patch(project_id)
    )
    run = client.post("/batches/run-now", json={"project_id": project_id}, headers=reviewer.headers)
    assert run.status_code == 201, run.text
    change_set_id = run.json()["data"]["change_set_id"]
    draft = client.get(f"/batches/{change_set_id}", headers=reviewer.headers).json()["data"]
    operation = draft["operations"][0]
    rejected = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
        json={"status": "rejected", "reject_reason": "not_relevant"},
        headers=reviewer.headers,
    )
    assert rejected.status_code == 200, rejected.text

    submitted = client.post(
        f"/graph-drafts/{change_set_id}/submit",
        json={"review_note": "All duplicates of existing questions."},
        headers=reviewer.headers,
    )

    assert submitted.status_code == 200, submitted.text
    closed = submitted.json()["data"]
    assert closed["status"] == "rejected"
    assert closed["reviewed_by"] == reviewer.user_id
    assert closed["reviewed_at"] == closed["submitted_at"]
    assert closed["review_note"] == "All duplicates of existing questions."
    assert closed["deferred_count"] == 0
    assert closed["reject_reason_counts"] == {"suggest_new_question": {"not_relevant": 1}}
    # It has left every queue: nothing to act on, nothing waiting, nothing to commit.
    assert client.get("/batches?mine=true", headers=reviewer.headers).json()["data"] == []
    assert (
        client.get("/batches?mine=true&status=submitted", headers=reviewer.headers).json()["data"]
        == []
    )
    owner_commit_queue = client.get(
        f"/batches?needs_commit=true&project_id={project_id}", headers=admin_auth_headers
    )
    assert owner_commit_queue.status_code == 200, owner_commit_queue.text
    assert owner_commit_queue.json()["data"] == []
    # ...but it stays on the record as a rejected Daily Review with its note.
    history = client.get(
        f"/batches?status=rejected&project_id={project_id}", headers=reviewer.headers
    )
    assert history.status_code == 200, history.text
    (item,) = history.json()["data"]
    assert item["change_set_id"] == change_set_id
    assert item["review_note"] == "All duplicates of existing questions."
    assert item["deferred_count"] == 0
    detail = client.get(f"/batches/{change_set_id}", headers=reviewer.headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["reject_reason_counts"] == {
        "suggest_new_question": {"not_relevant": 1}
    }
    # The source note is untouched: an all-negative review never archives evidence.
    note = client.get(f"/notes/{note_id}", headers=reviewer.headers)
    assert note.status_code == 200, note.text
    assert note.json()["data"]["status"] == "staged"


def test_records_list_review_memory_change_sets_filters_by_status_and_limit() -> None:
    api = repository_backed_api()
    actor = AuthContext(user_id=uuid4(), role=Role.ADMIN)
    project = api.create_project("Review memory", actor=actor)
    other_project = api.create_project("Other project", actor=actor)
    note = api.create_note(project_id=project.project_id, raw_content="Source capture", actor=actor)
    records = api.graph_drafts.records
    base = utc_now()

    def save(status: GraphChangeSetStatus, *, seconds_ago: int, project_id=None) -> GraphChangeSet:
        change_set = GraphChangeSet(
            change_set_id=uuid4(),
            project_id=project_id or project.project_id,
            source_note_id=note.note_id,
            model="fake",
            prompt_version="test",
            status=status,
            created_at=base - timedelta(seconds=seconds_ago),
        )
        change_set.operations.append(
            GraphChangeOperation(
                operation_id=uuid4(),
                change_set_id=change_set.change_set_id,
                sequence=1,
                op=GraphChangeOp.CREATE,
                entity_type=EntityType.QUESTION,
                semantic_type=GraphDraftSemanticType.SUGGEST_NEW_QUESTION,
                payload={"text": f"Proposal in {status.value}"},
            )
        )
        records.save_graph_change_set(change_set)
        return change_set

    ready = save(GraphChangeSetStatus.READY, seconds_ago=30)
    rejected = save(GraphChangeSetStatus.REJECTED, seconds_ago=20)
    committed = save(GraphChangeSetStatus.COMMITTED, seconds_ago=10)
    save(GraphChangeSetStatus.DRAFTING, seconds_ago=0)
    save(GraphChangeSetStatus.READY, seconds_ago=5, project_id=other_project.project_id)

    listed = records.list_review_memory_change_sets(
        project.project_id,
        statuses={
            GraphChangeSetStatus.READY,
            GraphChangeSetStatus.REJECTED,
            GraphChangeSetStatus.COMMITTED,
        },
        limit=10,
    )

    # Newest first, only the requested statuses, only this project, operations loaded.
    assert [item.change_set_id for item in listed] == [
        committed.change_set_id,
        rejected.change_set_id,
        ready.change_set_id,
    ]
    assert listed[0].operations[0].payload == {"text": "Proposal in committed"}
    limited = records.list_review_memory_change_sets(
        project.project_id,
        statuses={GraphChangeSetStatus.READY, GraphChangeSetStatus.REJECTED},
        limit=1,
    )
    assert [item.change_set_id for item in limited] == [rejected.change_set_id]
