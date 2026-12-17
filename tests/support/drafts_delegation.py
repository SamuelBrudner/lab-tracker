"""Drafts, operations and grants shared by delegated curation scenarios."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient

from lab_tracker.auth import utc_now
from tests.support.drafts_providers import FakeDraftClient


def token_headers(
    client: TestClient,
    headers: dict[str, str],
    *,
    scope: str,
    role: str = "admin",
) -> dict[str, str]:
    # Admin-minted tokens keep the admin role: an admin's project access comes
    # from the role, not from membership, so an editor token would be refused.
    response = client.post(
        "/auth/tokens",
        json={
            "label": f"curator-{scope}",
            "role": role,
            "read_only": False,
            "scope": scope,
            "expires_at": (utc_now() + timedelta(days=7)).isoformat(),
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["scope"] == scope
    return {"Authorization": f"Bearer {data['secret']}"}


def question_operation(project_id: str) -> dict[str, Any]:
    return {
        "client_ref": "q1",
        "op": "create",
        "entity_type": "question",
        "semantic_type": "suggest_new_question",
        "target_entity_id": None,
        "payload_json": json.dumps(
            {
                "project_id": project_id,
                "text": "Does the new whiteboard protocol improve yield?",
                "question_type": "descriptive",
                "status": "staged",
            }
        ),
        "rationale": "The whiteboard states a protocol question.",
        "confidence": 0.82,
        "source_refs": [],
    }


def curation_patch(*operations: dict[str, Any]) -> dict[str, Any]:
    return {
        "summary": "Drafted links",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": list(operations),
    }


def settings_path(project_id: str) -> str:
    return f"/projects/{project_id}/graph-draft-batch-settings/project-default"


def grant_curation(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    policy: str,
) -> dict[str, Any]:
    response = client.patch(
        settings_path(project_id),
        json={"delegated_curation": policy, "delegated_curation_acknowledged": True},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def draft_for_note(
    client: TestClient,
    headers: dict[str, str],
    note_id: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(patch)
    response = client.post(f"/notes/{note_id}/graph-drafts", headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def read_draft(client: TestClient, headers: dict[str, str], change_set_id: str) -> dict[str, Any]:
    response = client.get(f"/graph-drafts/{change_set_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def operations_by_semantic(draft: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {operation["semantic_type"]: operation for operation in draft["operations"]}
