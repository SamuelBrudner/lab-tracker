from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.app import create_app
from lab_tracker.auth import AuthContext, PrincipalType, Role
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.accounts import register_test_user
from tests.support.drafts import (
    create_analysis_note,
    create_project,
    me_user_id,
    stage_note,
    upload_image_note,
)
from tests.support.drafts_patches import batch_patch, draft_patch
from tests.support.drafts_providers import FakeBatchDraftClient, FakeDraftClient

_PUBLIC_OPENAI_BASE_URL = "https://api.openai.com/v1"


_ACK_REQUIRED = "requires explicit external-provider acknowledgement"


def test_enabling_cadence_with_external_provider_requires_acknowledgement(
    monkeypatch,
    migrated_sqlite_database_url: str,
) -> None:
    monkeypatch.setenv("LAB_TRACKER_OPENAI_BASE_URL", _PUBLIC_OPENAI_BASE_URL)
    with TestClient(create_app()) as local_client:
        admin = register_test_user(local_client, role=Role.ADMIN)
        project_id = create_project(local_client, admin.headers)
        settings_path = f"/projects/{project_id}/graph-draft-batch-settings"

        refused = local_client.patch(settings_path, json={"enabled": True}, headers=admin.headers)
        assert refused.status_code == 422, refused.text
        assert _ACK_REQUIRED in refused.json()["error"]["message"]
        assert (
            local_client.get(settings_path, headers=admin.headers).json()["data"]["enabled"]
            is False
        )

        acknowledged = local_client.patch(
            settings_path,
            json={"enabled": True, "external_provider_acknowledged": True},
            headers=admin.headers,
        )
        assert acknowledged.status_code == 200, acknowledged.text
        data = acknowledged.json()["data"]
        assert data["enabled"] is True
        assert data["external_provider_acknowledged_at"] is not None
        assert data["external_provider_acknowledged_by"] == admin.user_id
        assert data["external_context_policy"] == "own_notes_only"

        # The consent is recorded once on the row: later toggles need no re-send.
        assert (
            local_client.patch(
                settings_path, json={"enabled": False}, headers=admin.headers
            ).status_code
            == 200
        )
        again = local_client.patch(settings_path, json={"enabled": True}, headers=admin.headers)
        assert again.status_code == 200, again.text
        assert again.json()["data"]["external_provider_acknowledged_by"] == admin.user_id


def test_project_notes_policy_requires_acknowledgement_when_external(
    monkeypatch,
    migrated_sqlite_database_url: str,
) -> None:
    monkeypatch.setenv("LAB_TRACKER_OPENAI_BASE_URL", _PUBLIC_OPENAI_BASE_URL)
    with TestClient(create_app()) as local_client:
        admin = register_test_user(local_client, role=Role.ADMIN)
        project_id = create_project(local_client, admin.headers)
        settings_path = f"/projects/{project_id}/graph-draft-batch-settings"

        refused = local_client.patch(
            settings_path, json={"external_context_policy": "project_notes"}, headers=admin.headers
        )
        assert refused.status_code == 422, refused.text
        assert _ACK_REQUIRED in refused.json()["error"]["message"]

        widened = local_client.patch(
            settings_path,
            json={
                "external_context_policy": "project_notes",
                "external_provider_acknowledged": True,
            },
            headers=admin.headers,
        )
        assert widened.status_code == 200, widened.text
        assert widened.json()["data"]["external_context_policy"] == "project_notes"
        assert widened.json()["data"]["external_provider_acknowledged_by"] == admin.user_id

        current = local_client.get(settings_path, headers=admin.headers)
        assert current.json()["data"]["external_context_policy"] == "project_notes"
        assert current.json()["data"]["external_provider_acknowledged_at"] is not None
        # Narrowing back never needs consent, and the recorded consent stays.
        narrowed = local_client.patch(
            settings_path, json={"external_context_policy": "own_notes_only"}, headers=admin.headers
        )
        assert narrowed.status_code == 200, narrowed.text
        assert narrowed.json()["data"]["external_context_policy"] == "own_notes_only"
        assert narrowed.json()["data"]["external_provider_acknowledged_by"] == admin.user_id


def test_local_provider_enables_cadence_and_project_notes_without_acknowledgement(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    # tests/conftest.py points the provider base URL at a loopback host.
    project_id = create_project(client, admin_auth_headers)
    settings_path = f"/projects/{project_id}/graph-draft-batch-settings"
    enabled = client.patch(settings_path, json={"enabled": True}, headers=admin_auth_headers)
    assert enabled.status_code == 200, enabled.text
    widened = client.patch(
        settings_path, json={"external_context_policy": "project_notes"}, headers=admin_auth_headers
    )
    assert widened.status_code == 200, widened.text
    data = widened.json()["data"]
    assert data["external_context_policy"] == "project_notes"
    assert data["external_provider_acknowledged_at"] is None
    assert data["external_provider_acknowledged_by"] is None


def test_acknowledgement_rejects_non_interactive_service_token(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    from lab_tracker.errors import PermissionDeniedError

    project_id = create_project(client, admin_auth_headers)
    service_actor = AuthContext(
        user_id=uuid4(), role=Role.ADMIN, principal_type=PrincipalType.SERVICE
    )
    with client.app.state.db_session_factory() as session:
        api = client.app.state.lab_tracker_api.for_request(SQLAlchemyLabTrackerRepository(session))
        with pytest.raises(PermissionDeniedError, match="interactive human session"):
            api.update_graph_draft_batch_settings(
                UUID(project_id),
                external_provider_acknowledged=True,
                actor=service_actor,
            )


def test_batch_settings_reject_null_or_false_consent_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    settings_path = f"/projects/{project_id}/graph-draft-batch-settings"
    for body in (
        {"external_context_policy": None},
        {"external_provider_acknowledged": None},
        {"external_provider_acknowledged": False},
        {"external_context_policy": "everything"},
    ):
        response = client.patch(settings_path, json=body, headers=admin_auth_headers)
        assert response.status_code == 422, (body, response.text)


def test_capture_marked_exclude_via_patch_stays_out_of_run_now_batch(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    kept = stage_note(client, admin_auth_headers, project_id, "Keep me in the daily review.")
    excluded = stage_note(
        client, admin_auth_headers, project_id, "Personal aside, not for drafting."
    )
    marked = client.patch(
        f"/notes/{excluded}",
        json={"metadata": {"scheduled_graph_draft_policy": "exclude"}},
        headers=admin_auth_headers,
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["data"]["metadata"]["scheduled_graph_draft_policy"] == "exclude"
    rejected = client.patch(
        f"/notes/{kept}",
        json={"metadata": {"scheduled_graph_draft_policy": "always"}},
        headers=admin_auth_headers,
    )
    assert rejected.status_code == 422, rejected.text
    assert "scheduled_graph_draft_policy" in rejected.json()["error"]["message"]

    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    run = client.post(
        "/batches/run-now", json={"project_id": project_id}, headers=admin_auth_headers
    )
    assert run.status_code == 201, run.text
    assert run.json()["data"]["note_count"] == 1
    change_set_id = run.json()["data"]["change_set_id"]
    draft = client.get(f"/batches/{change_set_id}", headers=admin_auth_headers)
    assert draft.json()["data"]["source_note_ids"] == [kept]


def test_note_scoped_draft_with_external_provider_requires_acknowledgement(
    monkeypatch,
    migrated_sqlite_database_url: str,
) -> None:
    monkeypatch.setenv("LAB_TRACKER_OPENAI_BASE_URL", _PUBLIC_OPENAI_BASE_URL)
    with TestClient(create_app()) as local_client:
        admin = register_test_user(local_client, role=Role.ADMIN)
        project_id = create_project(local_client, admin.headers)
        note_id = upload_image_note(local_client, admin.headers, project_id)
        analysis_note_id = create_analysis_note(local_client, admin.headers, project_id)
        fake_client = FakeDraftClient(draft_patch(project_id))
        local_client.app.state.graph_draft_client_factory = lambda settings: fake_client

        refused = local_client.post(f"/notes/{note_id}/graph-drafts", headers=admin.headers)
        assert refused.status_code == 422, refused.text
        assert "external-provider acknowledgement" in refused.json()["error"]["message"]
        also_refused = local_client.post(
            f"/notes/{note_id}/graph-drafts",
            json={"mode": "graph_context", "external_provider_acknowledged": False},
            headers=admin.headers,
        )
        assert also_refused.status_code == 422, also_refused.text
        # The gate runs before any provider call or draft row.
        assert fake_client.calls == []
        listed = local_client.get(
            "/graph-drafts", params={"project_id": project_id}, headers=admin.headers
        )
        assert listed.json()["meta"]["total"] == 0

        accepted = local_client.post(
            f"/notes/{note_id}/graph-drafts",
            json={"mode": "graph_context", "external_provider_acknowledged": True},
            headers=admin.headers,
        )
        assert accepted.status_code == 201, accepted.text
        packet = accepted.json()["data"]["context_packet"]
        assert packet["external_provider_acknowledgement"]["acknowledged"] is True
        assert packet["external_provider_acknowledgement"]["actor_user_id"] == admin.user_id
        assert packet["external_provider_acknowledgement"]["acknowledged_at"]
        assert packet["external_context_policy"] == "own_notes_only"
        assert packet["context_owner"]["reviewer_user_id"] == admin.user_id

        analysis_refused = local_client.post(
            f"/notes/{analysis_note_id}/analysis-graph-drafts", headers=admin.headers
        )
        assert analysis_refused.status_code == 422, analysis_refused.text
        analysis_accepted = local_client.post(
            f"/notes/{analysis_note_id}/analysis-graph-drafts",
            json={"external_provider_acknowledged": True},
            headers=admin.headers,
        )
        assert analysis_accepted.status_code == 201, analysis_accepted.text
        analysis_packet = analysis_accepted.json()["data"]["context_packet"]
        assert (
            analysis_packet["external_provider_acknowledgement"]["actor_user_id"] == admin.user_id
        )


def test_local_provider_note_draft_needs_no_acknowledgement(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    # tests/conftest.py points the provider base URL at a loopback host.
    project_id = create_project(client, admin_auth_headers)
    note_id = upload_image_note(client, admin_auth_headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    created = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)
    assert created.status_code == 201, created.text
    packet = created.json()["data"]["context_packet"]
    assert "external_provider_acknowledgement" not in packet
    assert packet["external_context_policy"] == "own_notes_only"
    assert packet["context_owner"]["reviewer_user_id"] == me_user_id(client, admin_auth_headers)
