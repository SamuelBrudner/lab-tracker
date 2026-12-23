"""HTTP setup shared by note and batch draft scenarios."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi.testclient import TestClient

from lab_tracker.api import LabTrackerAPI
from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.drafts_patches import draft_patch
from tests.support.drafts_providers import FakeDraftClient
from tests.support.project_graph import create_project


def process_next_background_run(client: TestClient):
    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
            surface="background",
        )
        return api.process_next_graph_draft_batch_run(
            draft_client_factory=client.app.state.graph_draft_client_factory,
            app_settings=client.app.state.settings,
            actor=system_auth_context(),
        )


def create_draft_question(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    text: str = "Does the protocol improve yield?",
) -> str:
    response = client.post(
        "/questions",
        json={"project_id": project_id, "text": text, "question_type": "descriptive"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["question_id"]


def upload_image_note(client: TestClient, headers: dict[str, str], project_id: str) -> str:
    response = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("whiteboard.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["note_id"]


def create_analysis_note(client: TestClient, headers: dict[str, str], project_id: str) -> str:
    response = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": (
                "# Analysis run\n\nmethod_hash=abc123 code_version=deadbeef\n"
                "Fitted firing rate vs contrast; slope significant."
            ),
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["note_id"]


def stage_note(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    text: str,
    *,
    metadata: dict[str, str] | None = None,
    targets: list[dict[str, str]] | None = None,
) -> str:
    payload: dict[str, Any] = {"project_id": project_id, "raw_content": text, "status": "staged"}
    if metadata is not None:
        payload["metadata"] = metadata
    if targets is not None:
        payload["targets"] = targets
    response = client.post(
        "/notes",
        json=payload,
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["note_id"]


def capture_phone_note(
    client: TestClient, headers: dict[str, str], project_id: str, text: str
) -> str:
    return stage_note(
        client,
        headers,
        project_id,
        text,
        metadata={"capture_source": "mobile_capture", "capture_mode": "text"},
    )


def project_note_question(client: TestClient, headers: dict[str, str]) -> tuple[str, str, str]:
    project_id = create_project(client, headers)
    note_id = upload_image_note(client, headers, project_id)
    question_id = create_draft_question(client, headers, project_id)
    return project_id, note_id, question_id


def me_user_id(client: TestClient, headers: dict[str, str]) -> str:
    response = client.get("/auth/me", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]["user_id"]


def read_draft_pages(
    client: TestClient, headers: dict[str, str], path: str, *, total: int, **filters: str
) -> list[dict[str, Any]]:
    """Read one result at a time, including the empty page after the last result."""
    rows = []
    for offset in range(total + 1):
        response = client.get(
            path, params={**filters, "limit": 1, "offset": offset}, headers=headers
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["meta"] == {"limit": 1, "offset": offset, "total": total}, page["meta"]
        expected_count = 0 if offset == total else 1
        assert len(page["data"]) == expected_count, (path, offset, page["data"])
        rows.extend(page["data"])
    return rows


def create_note_draft(client: TestClient, headers: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """Create a real graph draft over a note; return (change_set_id, first_op)."""
    project_id = create_project(client, headers)
    note_id = upload_image_note(client, headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        draft_patch(project_id)
    )
    draft = client.post(f"/notes/{note_id}/graph-drafts", headers=headers)
    assert draft.status_code == 201, draft.text
    data = draft.json()["data"]
    return data["change_set_id"], data["operations"][0]


def accept_all_and_commit(
    client: TestClient, headers: dict[str, str], change_set_id: str
) -> httpx.Response:
    accepted = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=headers)
    assert accepted.status_code == 200, accepted.text
    return client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "link note"},
        headers=headers,
    )
