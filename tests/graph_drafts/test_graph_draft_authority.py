from __future__ import annotations

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.auth import AuthContext, PrincipalType, Role, utc_now
from lab_tracker.errors import AuthError, PermissionDeniedError, ValidationError
from lab_tracker.models import (
    AcceptanceMode,
    GraphChangeOperationStatus,
)
from tests.graph_drafts.context_helpers import request_api
from tests.support.drafts import create_note_draft


def _human_actor() -> AuthContext:
    """An interactive admin principal (the default principal_type is USER)."""
    return AuthContext(user_id=uuid4(), role=Role.ADMIN)


def test_is_interactive_admits_only_human_sessions() -> None:
    user = uuid4()
    for principal in (PrincipalType.USER, PrincipalType.DEVICE):
        actor = AuthContext(user_id=user, role=Role.ADMIN, principal_type=principal)
        assert actor.is_interactive, principal
    for principal in (PrincipalType.SERVICE, PrincipalType.SYSTEM):
        actor = AuthContext(user_id=user, role=Role.ADMIN, principal_type=principal)
        assert not actor.is_interactive, principal


def _service_actor() -> AuthContext:
    """A writable admin service-token principal (an lpat_ token maps to this)."""
    return AuthContext(user_id=uuid4(), role=Role.ADMIN, principal_type=PrincipalType.SERVICE)


def test_service_actor_cannot_commit_graph_change_set(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    """A delegated service token is not a person operating the review gate."""
    change_set_id, _ = create_note_draft(client, admin_auth_headers)
    with request_api(client) as api, pytest.raises(AuthError):
        api.commit_graph_change_set(
            UUID(change_set_id), message="token commit", actor=_service_actor()
        )


def test_writable_service_token_cannot_accept_or_commit_graph_draft(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    """Regression for the review finding: a writable admin lpat_ token may read and
    draft, but must never operate the human review gate (accept/commit)."""
    change_set_id, _ = create_note_draft(client, admin_auth_headers)
    issued = client.post(
        "/auth/tokens",
        json={
            "label": "automation",
            "role": "admin",
            "read_only": False,
            "expires_at": (utc_now() + timedelta(days=7)).isoformat(),
        },
        headers=admin_auth_headers,
    )
    assert issued.status_code == 201, issued.text
    token = {"Authorization": f"Bearer {issued.json()['data']['secret']}"}
    # The token is valid and may read the graph...
    assert client.get("/projects", headers=token).status_code == 200
    # ...but the accept and commit gates reject it.
    assert (
        client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token).status_code == 403
    )
    assert (
        client.post(
            f"/graph-drafts/{change_set_id}/commit",
            json={"message": "token commit"},
            headers=token,
        ).status_code
        == 403
    )


def test_system_actor_is_admin_but_not_interactive(client: TestClient) -> None:
    """Automation may DRAFT (admin-gated) yet never accept/commit (interactive-gated)."""
    authz = client.app.state.lab_tracker_api.project_authorization
    system = system_auth_context()
    assert authz.has_global_admin(system) is True
    authz.require_interactive(_human_actor(), action="Committing")
    with pytest.raises(PermissionDeniedError):
        authz.require_interactive(system, action="Committing")


def test_require_interactive_without_an_actor_is_an_authentication_failure(
    client: TestClient,
) -> None:
    authz = client.app.state.lab_tracker_api.project_authorization
    with pytest.raises(AuthError, match="Authentication required.") as excinfo:
        authz.require_interactive(None, action="Committing")
    assert not isinstance(excinfo.value, PermissionDeniedError)


def test_system_actor_cannot_commit_graph_change_set(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    change_set_id, _ = create_note_draft(client, admin_auth_headers)
    with request_api(client) as api, pytest.raises(AuthError):
        api.commit_graph_change_set(
            UUID(change_set_id), message="auto-commit", actor=system_auth_context()
        )


def test_system_actor_cannot_bulk_accept_operations(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    change_set_id, _ = create_note_draft(client, admin_auth_headers)
    with request_api(client) as api, pytest.raises(AuthError):
        api.bulk_accept_graph_change_operations(UUID(change_set_id), actor=system_auth_context())


def test_system_actor_cannot_accept_single_operation(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    change_set_id, operation = create_note_draft(client, admin_auth_headers)
    with request_api(client) as api, pytest.raises(AuthError):
        api.update_graph_change_operation(
            UUID(change_set_id),
            UUID(operation["operation_id"]),
            payload=operation["payload"],
            status=GraphChangeOperationStatus.ACCEPTED,
            actor=system_auth_context(),
        )


def test_human_owner_can_still_commit_after_automation_is_blocked(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    """The wall blocks automation without blocking the human review path."""
    change_set_id, _ = create_note_draft(client, admin_auth_headers)
    accept_all = client.post(
        f"/graph-drafts/{change_set_id}/accept-all", headers=admin_auth_headers
    )
    assert accept_all.status_code == 200
    with request_api(client) as api, pytest.raises(AuthError):
        api.commit_graph_change_set(
            UUID(change_set_id), message="auto", actor=system_auth_context()
        )
    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "human commit"},
        headers=admin_auth_headers,
    )
    assert commit.status_code == 200


def test_update_operation_rejects_auto_accepted_mode(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    change_set_id, operation = create_note_draft(client, admin_auth_headers)
    with request_api(client) as api, pytest.raises(ValidationError):
        api.update_graph_change_operation(
            UUID(change_set_id),
            UUID(operation["operation_id"]),
            payload=operation["payload"],
            status=GraphChangeOperationStatus.ACCEPTED,
            acceptance_mode=AcceptanceMode.AUTO_ACCEPTED,
            actor=_human_actor(),
        )
