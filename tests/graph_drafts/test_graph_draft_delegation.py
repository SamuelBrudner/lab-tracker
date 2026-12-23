"""Owner consent and the limits of delegated curation."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.app import create_app
from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.auth import (
    PAT_SCOPE_ALL,
    PAT_SCOPE_GRAPH_CURATE,
    PAT_SCOPE_STAGE_EVIDENCE,
    AuthContext,
    PrincipalType,
    Role,
    service_principal_can_access,
)
from lab_tracker.errors import PermissionDeniedError, ServiceScopeDeniedError
from lab_tracker.models import (
    DelegatedCurationPolicy,
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeSet,
    GraphChangeSetStatus,
    GraphDraftPurpose,
    GraphDraftSemanticType,
)
from lab_tracker.services.graph_draft_delegation import (
    DELEGATED_CURATION_ACKNOWLEDGEMENT_REQUIRED,
    DELEGATED_CURATION_PROJECT_LEVEL_ONLY,
    FULL_SEMANTIC_TYPES,
    ORGANIZE_SEMANTIC_TYPES,
    admitted_semantic_types,
    delegated_curation_actor,
    is_delegable_principal,
    policy_admits,
)
from tests.graph_drafts.context_helpers import request_api
from tests.support.accounts import register_test_user
from tests.support.drafts import (
    create_project,
)
from tests.support.drafts_delegation import grant_curation, settings_path

_ID = "0f5b2c1e-3a4d-4b6c-8d7e-9f0a1b2c3d4e"


def _service_actor(scope: str) -> AuthContext:
    return AuthContext(
        user_id=uuid4(),
        role=Role.ADMIN,
        principal_type=PrincipalType.SERVICE,
        service_scope=scope,
    )


def _operation(
    semantic_type: GraphDraftSemanticType | None,
    payload: dict[str, Any] | None = None,
) -> GraphChangeOperation:
    return GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=uuid4(),
        sequence=0,
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.NOTE,
        semantic_type=semantic_type,
        payload=payload or {},
    )


def test_organize_admits_only_links_and_full_admits_everything_but_clarifications() -> None:
    assert admitted_semantic_types(DelegatedCurationPolicy.OFF) == frozenset()
    assert admitted_semantic_types(DelegatedCurationPolicy.ORGANIZE) == ORGANIZE_SEMANTIC_TYPES
    assert {
        GraphDraftSemanticType.LINK_NOTE_TO_QUESTION,
        GraphDraftSemanticType.LINK_NOTE_TO_SESSION,
        GraphDraftSemanticType.LINK_NOTE_TO_DATASET,
        GraphDraftSemanticType.LINK_NOTE_TO_ANALYSIS,
        GraphDraftSemanticType.LINK_NODE_TO_GOAL,
    } == ORGANIZE_SEMANTIC_TYPES
    assert admitted_semantic_types(DelegatedCurationPolicy.FULL) == FULL_SEMANTIC_TYPES
    assert GraphDraftSemanticType.REQUEST_CLARIFICATION not in FULL_SEMANTIC_TYPES
    assert FULL_SEMANTIC_TYPES | {GraphDraftSemanticType.REQUEST_CLARIFICATION} == set(
        GraphDraftSemanticType
    )
    for policy in DelegatedCurationPolicy:
        assert not policy_admits(policy, _operation(None)), policy
        assert not policy_admits(
            policy, _operation(GraphDraftSemanticType.REQUEST_CLARIFICATION)
        ), policy
    assert policy_admits(
        DelegatedCurationPolicy.ORGANIZE,
        _operation(GraphDraftSemanticType.LINK_NODE_TO_GOAL, payload={"links": []}),
    )
    assert not policy_admits(
        DelegatedCurationPolicy.ORGANIZE, _operation(GraphDraftSemanticType.SUGGEST_NEW_QUESTION)
    )
    assert policy_admits(
        DelegatedCurationPolicy.FULL, _operation(GraphDraftSemanticType.RESOLVE_PREDICTION)
    )


def test_organize_admits_a_link_only_when_its_payload_only_links() -> None:
    # The link labels map to generic note and goal updates, so a payload that
    # also sets a note status or a goal title is not organizing.
    link = _operation(
        GraphDraftSemanticType.LINK_NOTE_TO_QUESTION,
        payload={"targets": [{"entity_type": "question", "entity_id": _ID}]},
    )
    assert policy_admits(DelegatedCurationPolicy.ORGANIZE, link)
    smuggled_status = _operation(
        GraphDraftSemanticType.LINK_NOTE_TO_QUESTION,
        payload={"targets": [], "status": "committed"},
    )
    assert not policy_admits(DelegatedCurationPolicy.ORGANIZE, smuggled_status)
    assert policy_admits(DelegatedCurationPolicy.FULL, smuggled_status)
    smuggled_transcript = _operation(
        GraphDraftSemanticType.LINK_NOTE_TO_SESSION,
        payload={"targets": [], "transcribed_text": "rewritten"},
    )
    assert not policy_admits(DelegatedCurationPolicy.ORGANIZE, smuggled_transcript)
    goal_title = _operation(
        GraphDraftSemanticType.LINK_NODE_TO_GOAL, payload={"links": [], "title": "renamed"}
    )
    assert not policy_admits(DelegatedCurationPolicy.ORGANIZE, goal_title)


def test_only_the_drafting_pass_and_graph_curate_tokens_may_act_on_a_grant() -> None:
    assert is_delegable_principal(system_auth_context())
    assert is_delegable_principal(delegated_curation_actor())
    assert is_delegable_principal(_service_actor(PAT_SCOPE_GRAPH_CURATE))
    assert not is_delegable_principal(_service_actor(PAT_SCOPE_ALL))
    assert not is_delegable_principal(_service_actor(PAT_SCOPE_STAGE_EVIDENCE))
    assert not is_delegable_principal(AuthContext(user_id=uuid4(), role=Role.ADMIN))
    assert not is_delegable_principal(None)
    assert delegated_curation_actor().is_system
    assert not delegated_curation_actor().is_interactive


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("GET", "/projects"),
        ("POST", "/notes"),
        ("POST", f"/notes/{_ID}/graph-drafts"),
        ("PATCH", f"/notes/{_ID}"),
        ("POST", "/batches/run-now"),
        ("PATCH", f"/graph-drafts/{_ID}/operations/{_ID}"),
        ("POST", f"/graph-drafts/{_ID}/accept-all"),
        ("POST", f"/graph-drafts/{_ID}/commit"),
    ),
)
def test_graph_curate_scope_opens_capture_and_the_review_gate(method: str, path: str) -> None:
    assert service_principal_can_access(
        method, path, read_only=False, role=Role.EDITOR, scope=PAT_SCOPE_GRAPH_CURATE
    )


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("POST", "/questions"),
        ("POST", "/datasets"),
        ("POST", "/claims"),
        ("POST", "/batches/run-due"),
        ("POST", f"/graph-drafts/{_ID}/submit"),
        ("POST", f"/graph-drafts/{_ID}/review"),
        ("POST", f"/graph-drafts/{_ID}/revise"),
        ("POST", f"/graph-drafts/{_ID}/accept-all/extra"),
        ("POST", f"/graph-drafts/{_ID}/commit/"),
        ("PATCH", f"/graph-drafts/{_ID}/operations/"),
        ("PATCH", f"/graph-drafts/{_ID}"),
        ("DELETE", f"/graph-drafts/{_ID}/operations/{_ID}"),
        ("POST", f"/notes/{_ID}/archive"),
        ("PATCH", f"/projects/{_ID}/graph-draft-batch-settings/project-default"),
        ("GET", "/auth/me"),
        ("POST", "/auth/tokens"),
    ),
)
def test_graph_curate_scope_keeps_every_other_write_closed(method: str, path: str) -> None:
    assert not service_principal_can_access(
        method, path, read_only=False, role=Role.ADMIN, scope=PAT_SCOPE_GRAPH_CURATE
    )


def test_graph_curate_scope_respects_read_only_and_viewer_role() -> None:
    for read_only, role in ((True, Role.EDITOR), (False, Role.VIEWER)):
        assert service_principal_can_access(
            "GET", "/projects", read_only=read_only, role=role, scope=PAT_SCOPE_GRAPH_CURATE
        )
        for method, path in (
            ("POST", "/batches/run-now"),
            ("POST", f"/graph-drafts/{_ID}/accept-all"),
            ("POST", f"/graph-drafts/{_ID}/commit"),
        ):
            assert not service_principal_can_access(
                method, path, read_only=read_only, role=role, scope=PAT_SCOPE_GRAPH_CURATE
            ), (read_only, role, method, path)


def test_widening_delegated_curation_needs_the_acknowledgement_in_the_same_request(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    path = settings_path(project_id)

    refused = client.patch(
        path, json={"delegated_curation": "organize"}, headers=admin_auth_headers
    )
    assert refused.status_code == 422, refused.text
    assert DELEGATED_CURATION_ACKNOWLEDGEMENT_REQUIRED in refused.json()["error"]["message"]
    current = client.get(path, headers=admin_auth_headers).json()["data"]
    assert current["delegated_curation"] == "off"
    assert current["delegated_curation_granted_at"] is None

    granted = grant_curation(client, admin_auth_headers, project_id, "organize")
    assert granted["delegated_curation"] == "organize"
    assert granted["delegated_curation_granted_at"] is not None
    assert granted["delegated_curation_granted_by"] == granted["updated_by"]

    # Each widening is a fresh act of consent, never inherited from the last one.
    widened = client.patch(path, json={"delegated_curation": "full"}, headers=admin_auth_headers)
    assert widened.status_code == 422, widened.text
    assert (
        grant_curation(client, admin_auth_headers, project_id, "full")["delegated_curation"]
        == "full"
    )


def test_narrowing_delegated_curation_needs_no_acknowledgement_and_clears_the_grant(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    grant_curation(client, admin_auth_headers, project_id, "full")

    narrowed = client.patch(
        settings_path(project_id), json={"delegated_curation": "off"}, headers=admin_auth_headers
    )
    assert narrowed.status_code == 200, narrowed.text
    data = narrowed.json()["data"]
    assert data["delegated_curation"] == "off"
    assert data["delegated_curation_granted_at"] is None
    assert data["delegated_curation_granted_by"] is None
    # Repeating the current value is a no-op, not a consent event.
    again = client.patch(
        settings_path(project_id), json={"delegated_curation": "off"}, headers=admin_auth_headers
    )
    assert again.status_code == 200, again.text
    assert again.json()["data"]["updated_at"] == data["updated_at"]


def test_personal_settings_rows_never_carry_a_grant(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    personal = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={"delegated_curation": "organize", "delegated_curation_acknowledged": True},
        headers=admin_auth_headers,
    )
    assert personal.status_code == 422, personal.text
    assert DELEGATED_CURATION_PROJECT_LEVEL_ONLY in personal.json()["error"]["message"]
    # The personal row exists (it inherits the project default) and stays off.
    personal_row = client.get(
        f"/projects/{project_id}/graph-draft-batch-settings", headers=admin_auth_headers
    ).json()["data"]
    assert personal_row["delegated_curation"] == "off"


def test_personal_route_refuses_the_grant_even_with_auth_disabled(
    monkeypatch, migrated_sqlite_database_url: str
) -> None:
    # An auth-disabled host routes the personal endpoint to the project-default
    # row, so the refusal is the route's, not the row's.
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "false")
    with TestClient(create_app()) as local_client:
        project_id = local_client.post("/projects", json={"name": "Local"}).json()["data"][
            "project_id"
        ]
        refused = local_client.patch(
            f"/projects/{project_id}/graph-draft-batch-settings",
            json={"delegated_curation": "full", "delegated_curation_acknowledged": True},
        )
        assert refused.status_code == 422, refused.text
        assert DELEGATED_CURATION_PROJECT_LEVEL_ONLY in refused.json()["error"]["message"]
        current = local_client.get(settings_path(project_id)).json()["data"]
        assert current["delegated_curation"] == "off"
        # The project-default endpoint still grants, as the owner's act.
        granted = local_client.patch(
            settings_path(project_id),
            json={"delegated_curation": "organize", "delegated_curation_acknowledged": True},
        )
        assert granted.status_code == 200, granted.text
        assert granted.json()["data"]["delegated_curation"] == "organize"


def test_grant_patch_rejects_malformed_consent_bodies(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    for body in (
        {"delegated_curation_acknowledged": True},
        {"delegated_curation": None},
        {"delegated_curation_acknowledged": None},
        {"delegated_curation_acknowledged": False},
        {"delegated_curation": "everything"},
        {"delegated_curation": "organize", "delegated_curation_acknowledged": False},
    ):
        response = client.patch(settings_path(project_id), json=body, headers=admin_auth_headers)
        assert response.status_code == 422, (body, response.text)


def test_granting_is_an_owners_interactive_act(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    contributor = register_test_user(client, role=Role.EDITOR)
    membership = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": contributor.user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert membership.status_code in {200, 201}, membership.text
    refused = client.patch(
        settings_path(project_id),
        json={"delegated_curation": "organize", "delegated_curation_acknowledged": True},
        headers=contributor.headers,
    )
    assert refused.status_code == 403, refused.text

    with (
        request_api(client) as api,
        pytest.raises(PermissionDeniedError, match="interactive human session"),
    ):
        api.update_graph_draft_batch_settings(
            UUID(project_id),
            delegated_curation=DelegatedCurationPolicy.ORGANIZE,
            delegated_curation_acknowledged=True,
            actor=_service_actor(PAT_SCOPE_ALL),
        )
    with (
        request_api(client) as api,
        pytest.raises(PermissionDeniedError, match="interactive human session"),
    ):
        api.update_graph_draft_batch_settings(
            UUID(project_id),
            delegated_curation=DelegatedCurationPolicy.ORGANIZE,
            delegated_curation_acknowledged=True,
            actor=system_auth_context(),
        )
    assert (
        client.get(settings_path(project_id), headers=admin_auth_headers).json()["data"][
            "delegated_curation"
        ]
        == "off"
    )


def test_narrowing_between_grants_still_needs_the_acknowledgement(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    grant_curation(client, admin_auth_headers, project_id, "full")
    refused = client.patch(
        settings_path(project_id),
        json={"delegated_curation": "organize"},
        headers=admin_auth_headers,
    )
    assert refused.status_code == 422, refused.text
    assert DELEGATED_CURATION_ACKNOWLEDGEMENT_REQUIRED in refused.json()["error"]["message"]
    granted = grant_curation(client, admin_auth_headers, project_id, "organize")
    assert granted["delegated_curation"] == "organize"
    assert granted["delegated_curation_granted_at"] is not None


def test_graph_curate_token_only_previews_evidence_bundles() -> None:
    from lab_tracker.routes.shared import ensure_scope_allows_evidence_bundle

    curate = _service_actor(PAT_SCOPE_GRAPH_CURATE)
    ensure_scope_allows_evidence_bundle(curate, dry_run=True)
    with pytest.raises(ServiceScopeDeniedError, match="dry_run=true"):
        ensure_scope_allows_evidence_bundle(curate, dry_run=False)


def test_member_onboarding_drafts_are_never_delegated(client: TestClient) -> None:
    change_set = GraphChangeSet(
        change_set_id=uuid4(),
        project_id=uuid4(),
        source_note_id=uuid4(),
        model="fake",
        prompt_version="v1",
        purpose=GraphDraftPurpose.MEMBER_CHECKPOINT_ALIGNMENT,
        status=GraphChangeSetStatus.READY,
        operations=[_operation(GraphDraftSemanticType.LINK_NOTE_TO_QUESTION)],
    )
    with request_api(client) as api:
        authorization = api.project_authorization
        with pytest.raises(PermissionDeniedError, match="never delegated"):
            authorization.require_delegated_grant(
                system_auth_context(), change_set=change_set, action="Accepting graph operations"
            )
        with pytest.raises(ValueError):
            authorization.require_delegated_grant(
                AuthContext(user_id=uuid4(), role=Role.ADMIN),
                change_set=change_set,
                action="Accepting graph operations",
            )
        assert api.apply_delegated_curation(change_set) is change_set
