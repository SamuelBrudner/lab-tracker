from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from lab_tracker.app import create_app
from lab_tracker.auth import Role
from lab_tracker.db_models import (
    GraphDraftBatchSettingsModel,
)
from lab_tracker.services import graph_draft_batch_policy, graph_draft_scheduling
from lab_tracker.sqlalchemy_repository_parts.repository import SQLAlchemyLabTrackerRepository
from tests.graph_drafts.context_helpers import api_datetime
from tests.support.accounts import register_test_user
from tests.support.concurrent_edits import pending_update
from tests.support.drafts import create_project, process_next_background_run, stage_note
from tests.support.drafts_patches import batch_patch
from tests.support.drafts_providers import FakeBatchDraftClient


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_personal_cadence_and_owner_project_template_are_independent(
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

    default_path = f"/projects/{project_id}/graph-draft-batch-settings/project-default"
    personal_path = f"/projects/{project_id}/graph-draft-batch-settings"
    project_default = client.patch(
        default_path,
        json={"enabled": True, "cadence_minutes": 720},
        headers=admin_auth_headers,
    )
    assert project_default.status_code == 200
    assert project_default.json()["data"]["user_id"] is None

    inherited_first = client.get(personal_path, headers=first.headers)
    inherited_second = client.get(personal_path, headers=second.headers)
    assert inherited_first.json()["data"]["user_id"] == first.user_id
    assert inherited_second.json()["data"]["user_id"] == second.user_id
    assert inherited_first.json()["data"]["cadence_minutes"] == 720
    assert inherited_second.json()["data"]["cadence_minutes"] == 720

    updated_first = client.patch(
        personal_path,
        json={"enabled": True, "cadence_minutes": 1440},
        headers=first.headers,
    )
    assert updated_first.status_code == 200
    assert updated_first.json()["data"]["user_id"] == first.user_id
    assert updated_first.json()["data"]["cadence_minutes"] == 1440
    assert (
        client.get(personal_path, headers=second.headers).json()["data"]["cadence_minutes"] == 720
    )
    assert (
        client.get(default_path, headers=admin_auth_headers).json()["data"]["cadence_minutes"]
        == 720
    )

    forbidden_default = client.patch(
        default_path,
        json={"cadence_minutes": 10080},
        headers=first.headers,
    )
    spoofed_beneficiary = client.patch(
        personal_path,
        json={"enabled": True, "user_id": second.user_id},
        headers=first.headers,
    )
    spoofed_read = client.get(
        personal_path,
        params={"user_id": second.user_id},
        headers=first.headers,
    )
    null_beneficiary = client.patch(
        personal_path,
        json={"enabled": True, "user_id": None},
        headers=first.headers,
    )
    default_with_user = client.patch(
        default_path,
        json={"enabled": True, "user_id": first.user_id},
        headers=admin_auth_headers,
    )
    assert forbidden_default.status_code == 403
    assert spoofed_beneficiary.status_code == 422
    assert spoofed_read.status_code == 403
    assert null_beneficiary.status_code == 422
    assert default_with_user.status_code == 422


def test_auth_disabled_cadence_keeps_the_single_legacy_reviewer_bucket(
    monkeypatch,
    migrated_sqlite_database_url: str,
) -> None:
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "false")
    with TestClient(create_app()) as local_client:
        project = local_client.post("/projects", json={"name": "Local Daily Review"})
        project_id = project.json()["data"]["project_id"]
        settings_path = f"/projects/{project_id}/graph-draft-batch-settings"
        settings = local_client.patch(settings_path, json={"enabled": True})
        assert settings.status_code == 200
        assert settings.json()["data"]["user_id"] is None
        synthetic_user_id = str(uuid4())
        assert (
            local_client.get(settings_path, params={"user_id": synthetic_user_id}).status_code
            == 422
        )
        assert (
            local_client.patch(
                settings_path,
                json={"enabled": True, "user_id": synthetic_user_id},
            ).status_code
            == 422
        )
        stage_note(local_client, {}, project_id, "Local staged note.")
        with local_client.app.state.db_session_factory() as session:
            row = session.scalar(
                select(GraphDraftBatchSettingsModel).where(
                    GraphDraftBatchSettingsModel.project_id == project_id
                )
            )
            assert row.user_id is None
            row.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            session.commit()
        fake_client = FakeBatchDraftClient(batch_patch(project_id))
        local_client.app.state.graph_draft_client_factory = lambda _settings: fake_client
        due = local_client.post("/batches/run-due")
        assert due.status_code == 200
        assert len(due.json()["data"]) == 1
        assert due.json()["data"][0]["review_assignee_user_id"] is None
        assert due.json()["data"][0]["review_assignee"] is not None


def test_batch_cadence_settings_are_user_visible_and_rescheduled(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)

    defaults = client.get(
        f"/projects/{project_id}/graph-draft-batch-settings",
        headers=admin_auth_headers,
    )
    assert defaults.status_code == 200
    assert defaults.json()["data"]["enabled"] is False
    assert defaults.json()["data"]["cadence_minutes"] == 1440
    assert defaults.json()["data"]["next_run_at"] is None
    with client.app.state.db_session_factory() as session:
        persisted_default = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
    assert persisted_default is None

    updated = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={
            "enabled": True,
            "cadence_minutes": 720,
            "run_at_local_time": "07:30",
            "timezone_name": "America/New_York",
        },
        headers=admin_auth_headers,
    )
    assert updated.status_code == 200
    payload = updated.json()["data"]
    assert payload["cadence_minutes"] == 720
    assert payload["run_at_local_time"] == "07:30"
    assert payload["next_run_at"]


@pytest.mark.parametrize(
    "start, zone",
    [
        pytest.param("2027-01-04T23:15+00:00", "UTC", id="across-midnight"),
        pytest.param("2027-11-07T05:15+00:00", "America/New_York", id="repeated-hour"),
    ],
)
def test_hourly_review_keeps_one_hour_between_runs(
    client, admin_auth_headers, monkeypatch, start, zone
):
    project = create_project(client, admin_auth_headers)
    path = f"/projects/{project}/graph-draft-batch-settings"
    client.headers.update(admin_auth_headers)
    now = datetime.fromisoformat(start)
    monkeypatch.setattr(graph_draft_batch_policy, "utc_now", lambda: now)
    monkeypatch.setattr(graph_draft_scheduling, "utc_now", lambda: now)
    client.app.state.graph_draft_client_factory = lambda _: FakeBatchDraftClient(
        batch_patch(project)
    )
    settings = client.patch(
        path,
        json={
            "enabled": True,
            "cadence_minutes": 60,
            "run_at_local_time": "18:15",
            "timezone_name": zone,
        },
    )
    assert settings.status_code == 200, settings.text
    for _ in range(2):
        now += timedelta(hours=1)
        saved = client.get(path).json()["data"]
        assert api_datetime(saved["next_run_at"]) == now
        due = client.post("/batches/run-due")
        assert due.status_code == 200, due.text
        next_run = client.get(path).json()["data"]["next_run_at"]
        assert api_datetime(next_run) == now + timedelta(hours=1)


@pytest.mark.parametrize(
    "cadence, local_time, first_due, poll, next_due",
    [
        # A Monday poll should keep the weekly Sunday slot across spring forward.
        (10080, "18:00", "2027-03-07T23:00", "2027-03-08T10:00", "2027-03-14T22:00"),
        # Skip missed weeks, even when polling after the local start time.
        (10080, "18:00", "2027-03-07T23:00", "2027-03-23T23:00", "2027-03-28T22:00"),
        # Polling during the repeated hour must not schedule a second daily review.
        (1440, "01:30", "2027-11-07T05:30", "2027-11-07T06:00", "2027-11-08T06:30"),
    ],
)
def test_late_poll_preserves_local_review_days(
    client, admin_auth_headers, monkeypatch, cadence, local_time, first_due, poll, next_due
):
    project = create_project(client, admin_auth_headers)
    path = f"/projects/{project}/graph-draft-batch-settings"
    client.headers.update(admin_auth_headers)
    now = datetime.fromisoformat(first_due + "+00:00") - timedelta(minutes=30)
    monkeypatch.setattr(graph_draft_batch_policy, "utc_now", lambda: now)
    monkeypatch.setattr(graph_draft_scheduling, "utc_now", lambda: now)
    client.app.state.graph_draft_client_factory = lambda _: FakeBatchDraftClient(
        batch_patch(project)
    )
    settings = client.patch(
        path,
        json={
            "enabled": True,
            "cadence_minutes": cadence,
            "run_at_local_time": local_time,
            "timezone_name": "America/New_York",
        },
    )
    assert settings.status_code == 200, settings.text
    assert api_datetime(settings.json()["data"]["next_run_at"]) == datetime.fromisoformat(
        first_due + "+00:00"
    )
    now = datetime.fromisoformat(poll + "+00:00")
    due = client.post("/batches/run-due")
    assert due.status_code == 200, due.text
    saved = client.get(path).json()["data"]
    assert api_datetime(saved["next_run_at"]) == datetime.fromisoformat(next_due + "+00:00")


@pytest.mark.parametrize(
    "invalid",
    [
        {"cadence_minutes": 10**20},
        {"timezone_name": ""},
        {"timezone_name": "America//New_York"},
        {"timezone_name": "Unknown/Zone"},
        {"run_at_local_time": "1:5"},
        {"run_at_local_time": "0007:30"},
        {"run_at_local_time": "24:00"},
        {"run_at_local_time": "12:60"},
    ],
)
def test_invalid_schedule_keeps_the_previous_settings(client, admin_auth_headers, invalid):
    project = create_project(client, admin_auth_headers)
    path = f"/projects/{project}/graph-draft-batch-settings"
    client.headers.update(admin_auth_headers)
    saved = client.patch(
        path, json={"enabled": True, "timezone_name": "UTC", "run_at_local_time": "07:30"}
    )
    assert saved.status_code == 200, saved.text
    response = client.patch(path, json={"cadence_minutes": 60, **invalid})
    assert response.status_code == 422, response.text
    assert client.get(path).json()["data"] == saved.json()["data"]


@pytest.mark.parametrize(
    "initial, delayed, revoke",
    [
        ({"enabled": True}, {"run_at_local_time": "02:45"}, {"enabled": False}),
        (
            {"notification_email": "me@example.org"},
            {"email_notifications_enabled": True},
            {"notification_email": None},
        ),
    ],
)
def test_pending_review_edit_preserves_a_newer_opt_out(
    client, admin_auth_headers, initial, delayed, revoke
):
    project = create_project(client, admin_auth_headers)
    path = f"/projects/{project}/graph-draft-batch-settings"
    client.app.state.settings.review_email_enabled = True
    client.headers.update(admin_auth_headers)
    assert client.patch(path, json=initial).status_code == 200

    def edit():
        return client.patch(path, json=delayed)

    with pending_update(client.app.state.db_engine, "graph_draft_batch_settings", edit) as pending:
        stopped = client.patch(path, json=revoke)
        assert stopped.status_code == 200, stopped.text

    assert client.get(path).json()["data"] == stopped.json()["data"]
    assert pending.result().status_code == 409


def test_first_notification_save_cannot_restore_a_disabled_project_schedule(
    client, admin_auth_headers
):
    _check_first_notification_save(client, admin_auth_headers)


@pytest.mark.postgres
def test_postgres_project_opt_out_during_first_notification_save(
    postgres_client, postgres_admin_auth_headers
):
    _check_first_notification_save(postgres_client, postgres_admin_auth_headers)


def _check_first_notification_save(client, admin_auth_headers):
    project = create_project(client, admin_auth_headers)
    path = f"/projects/{project}/graph-draft-batch-settings"
    default = f"{path}/project-default"
    client.headers.update(admin_auth_headers)
    assert client.patch(default, json={"enabled": True}).status_code == 200

    def save_address():
        return client.patch(path, json={"notification_email": "me@example.org"})

    with pending_update(client.app.state.db_engine, None, save_address) as pending:
        assert client.patch(default, json={"enabled": False}).status_code == 200

    assert pending.result().status_code == 409
    settings = client.get(path).json()["data"]
    assert settings["enabled"] is False
    assert settings["notification_email"] is None
    assert save_address().status_code == 200
    saved = client.get(path).json()["data"]
    assert saved["notification_email"] == "me@example.org"
    assert saved["enabled"] is False
    assert saved["next_run_at"] is None


def test_empty_batch_settings_patch_does_not_materialize_default_row(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)

    response = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["enabled"] is False
    with client.app.state.db_session_factory() as session:
        persisted = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
    assert persisted is None


def test_run_due_isolates_project_errors_and_continues(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    first_project_id = create_project(client, admin_auth_headers)
    second_project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, first_project_id, "First due project.")
    stage_note(client, admin_auth_headers, second_project_id, "Second due project.")
    for project_id in (first_project_id, second_project_id):
        payload: dict[str, Any] = {"enabled": True}
        if project_id == second_project_id:
            payload |= {
                "cadence_minutes": 1440,
                "run_at_local_time": "00:00",
                "timezone_name": "UTC",
            }
        response = client.patch(
            f"/projects/{project_id}/graph-draft-batch-settings",
            json=payload,
            headers=admin_auth_headers,
        )
        assert response.status_code == 200

    past = datetime.now(timezone.utc) - timedelta(hours=1)
    with client.app.state.db_session_factory() as session:
        first = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == first_project_id
            )
        )
        second = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == second_project_id
            )
        )
        first.next_run_at = past
        second.next_run_at = past + timedelta(seconds=1)
        session.commit()

    calls = 0
    api_key = "nonstandard scheduled/google secret"
    client.app.state.settings.google_api_key = api_key
    healthy_client = FakeBatchDraftClient(batch_patch(second_project_id))

    def factory(settings):  # noqa: ANN001
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(
                f"factory down for {api_key} at https://provider.test/v1?key={api_key}&retry=true"
            )
        return healthy_client

    client.app.state.graph_draft_client_factory = factory

    response = client.post("/batches/run-due", headers=admin_auth_headers)

    assert response.status_code == 200
    runs = response.json()["data"]
    assert [run["status"] for run in runs] == ["failed", "ready"]
    assert runs[0]["error_metadata"]["category"] == "scheduler_error"
    assert "factory down" in runs[0]["error_metadata"]["message"]
    assert api_key not in runs[0]["error_metadata"]["message"]
    assert "?key=" not in runs[0]["error_metadata"]["message"]
    assert runs[1]["project_id"] == second_project_id
    assert healthy_client.closed is True

    settings = client.get(
        f"/projects/{second_project_id}/graph-draft-batch-settings",
        headers=admin_auth_headers,
    )
    assert settings.status_code == 200
    window_end = api_datetime(runs[1]["window_end"])
    expected_next_run_at = datetime.combine(
        (window_end + timedelta(days=1)).date(),
        time.min,
        tzinfo=timezone.utc,
    )
    assert api_datetime(settings.json()["data"]["next_run_at"]) == expected_next_run_at


def test_background_run_due_partitions_by_note_author_and_assigns_reviewers(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    first = register_test_user(client, role=Role.VIEWER)
    second = register_test_user(client, role=Role.VIEWER)
    for user_id in (first.user_id, second.user_id):
        response = client.post(
            f"/projects/{project_id}/members",
            json={"user_id": user_id, "role": "contributor"},
            headers=admin_auth_headers,
        )
        assert response.status_code == 201
    first_note = stage_note(client, first.headers, project_id, "First user's staged note.")
    second_note = stage_note(client, second.headers, project_id, "Second user's staged note.")
    settings = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings/project-default",
        json={"enabled": True},
        headers=admin_auth_headers,
    )
    assert settings.status_code == 200
    with client.app.state.db_session_factory() as session:
        row = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
        row.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.commit()
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    client.app.state.settings.graph_draft_background_enabled = True

    response = client.post("/batches/run-due", headers=admin_auth_headers)

    assert response.status_code == 200
    queued_runs = response.json()["data"]
    assert len(queued_runs) == 2
    assert {run["status"] for run in queued_runs} == {"pending"}
    assert {run["review_assignee_user_id"] for run in queued_runs} == {
        first.user_id,
        second.user_id,
    }
    assert {tuple(run["source_note_ids"]) for run in queued_runs} == {
        (first_note,),
        (second_note,),
    }
    assert fake_client.calls == []

    processed = []
    for _ in queued_runs:
        run = process_next_background_run(client)
        assert run is not None
        processed.append(run)

    assert {run.review_assignee_user_id for run in processed} == {
        UUID(first.user_id),
        UUID(second.user_id),
    }
    first_run = next(run for run in processed if str(run.review_assignee_user_id) == first.user_id)
    first_draft = client.get(
        f"/batches/{first_run.change_set_id}",
        headers=admin_auth_headers,
    )
    assert first_draft.status_code == 200
    first_payload = first_draft.json()["data"]
    assert first_payload["review_assignee_user_id"] == first.user_id
    operation = first_payload["operations"][0]

    wrong_user = client.patch(
        f"/graph-drafts/{first_run.change_set_id}/operations/{operation['operation_id']}",
        json={"payload": operation["payload"], "status": "accepted"},
        headers=second.headers,
    )
    assert wrong_user.status_code == 422
    assert "assigned reviewer" in wrong_user.json()["error"]["message"]

    accepted = client.patch(
        f"/graph-drafts/{first_run.change_set_id}/operations/{operation['operation_id']}",
        json={"payload": operation["payload"], "status": "accepted"},
        headers=first.headers,
    )
    assert accepted.status_code == 200
    submitted = client.post(
        f"/graph-drafts/{first_run.change_set_id}/submit",
        headers=first.headers,
    )
    assert submitted.status_code == 200


def test_batch_settings_claim_requires_observed_next_run_at(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    response = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"enabled": True},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200
    past = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first_next_run_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    second_next_run_at = datetime(2026, 1, 3, tzinfo=timezone.utc)

    with client.app.state.db_session_factory() as session:
        settings = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
        settings.next_run_at = past
        session.commit()

    with client.app.state.db_session_factory() as session:
        repository = SQLAlchemyLabTrackerRepository(session)
        due_settings = repository.list_due_graph_draft_batch_settings(
            datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
        )
        observed_next_run_at = due_settings[0].next_run_at

        claimed = repository.claim_due_graph_draft_batch_settings(
            due_settings[0].settings_id,
            observed_next_run_at=observed_next_run_at,
            next_run_at=first_next_run_at,
            updated_at=datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc),
            updated_by="scheduler",
        )
        stale = repository.claim_due_graph_draft_batch_settings(
            due_settings[0].settings_id,
            observed_next_run_at=observed_next_run_at,
            next_run_at=second_next_run_at,
            updated_at=datetime(2026, 1, 1, 0, 2, tzinfo=timezone.utc),
            updated_by="scheduler",
        )
        session.commit()

    assert claimed is not None
    assert claimed.next_run_at == first_next_run_at
    assert stale is None
    with client.app.state.db_session_factory() as session:
        persisted = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
        persisted_next_run_at = persisted.next_run_at
        if persisted_next_run_at.tzinfo is None:
            persisted_next_run_at = persisted_next_run_at.replace(tzinfo=timezone.utc)
        else:
            persisted_next_run_at = persisted_next_run_at.astimezone(timezone.utc)
        assert persisted_next_run_at == first_next_run_at


def test_run_due_skips_settings_lost_to_concurrent_claim(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    monkeypatch,
) -> None:
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "This due note must not draft.")
    response = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"enabled": True},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200
    with client.app.state.db_session_factory() as session:
        settings = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
        settings.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.commit()

    def lost_claim(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        return None

    def factory(settings):  # noqa: ANN001
        raise AssertionError("lost scheduled claims must not start a draft client")

    monkeypatch.setattr(
        SQLAlchemyLabTrackerRepository,
        "claim_due_graph_draft_batch_settings",
        lost_claim,
    )
    client.app.state.graph_draft_client_factory = factory

    response = client.post("/batches/run-due", headers=admin_auth_headers)

    assert response.status_code == 200
    assert response.json()["data"] == []


def test_read_only_admin_service_token_can_run_due_batches(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Scheduled service token note.")
    response = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"enabled": True},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200
    with client.app.state.db_session_factory() as session:
        settings = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
        settings.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.commit()
    issued = client.post(
        "/auth/tokens",
        json={
            "label": "Daily review automation",
            "role": "admin",
            "read_only": True,
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
        },
        headers=admin_auth_headers,
    )
    assert issued.status_code == 201, issued.text
    service_headers = _auth_headers(issued.json()["data"]["secret"])
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post("/batches/run-due", headers=service_headers)

    assert response.status_code == 200, response.text
    runs = response.json()["data"]
    assert len(runs) == 1
    assert runs[0]["status"] == "ready"
    assert runs[0]["project_id"] == project_id


def test_run_due_rejects_non_admin_user(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    viewer_headers = register_test_user(client).headers
    project_id = create_project(client, admin_auth_headers)
    response = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"enabled": True},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200
    with client.app.state.db_session_factory() as session:
        settings = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
        settings.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        session.commit()

    def factory(settings):  # noqa: ANN001
        raise AssertionError("non-admin scheduled runs must not start a draft client")

    client.app.state.graph_draft_client_factory = factory

    response = client.post("/batches/run-due", headers=viewer_headers)

    assert response.status_code == 403
    assert response.json()["error"] == {
        "code": "forbidden",
        "message": "Only admins can run scheduled batch drafts.",
        "issues": None,
    }
