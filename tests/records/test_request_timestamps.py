"""Timestamps that fit the local calendar can fall outside UTC after conversion."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.support.drafts import create_project

EARLY = "0001-01-01T00:00:00+14:00"
LATE = "9999-12-31T23:59:59-12:00"


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("/sessions", "since"),
        ("/notes", "until"),
        ("/datasets", "since"),
        ("/analyses", "until"),
        ("/claims", "since"),
        ("/visualizations", "until"),
        ("/projects/{project_id}/draft-quality", "since"),
        ("/projects/{project_id}/review-engagement", "since"),
        ("/usage-events/summary", "start"),
        ("/supervision-edges", "as_of"),
    ],
)
def test_time_filters_report_the_invalid_field(
    client: TestClient, admin_auth_headers: dict[str, str], path: str, field: str
) -> None:
    if "{project_id}" in path:
        path = path.format(project_id=create_project(client, admin_auth_headers))
    params = {"active_only": "true"} if path == "/supervision-edges" else {}
    response = client.get(
        path,
        params={**params, field: EARLY if field != "until" else LATE},
        headers=admin_auth_headers,
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["issues"][0]["field"] == f"query.{field}"


@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("/assistant/decision-context", {"task_kind": "progress_review", "query": "What changed?"}),
        ("/batches/run-now", {}),
    ],
)
def test_invalid_activity_window_is_a_request_error(
    client: TestClient, admin_auth_headers: dict[str, str], path: str, fields: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    response = client.post(
        path, json={"project_id": project_id, **fields, "since": EARLY}, headers=admin_auth_headers
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["issues"][0]["field"] == "since"


def test_failed_session_start_does_not_consume_the_retry_id(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    body = {"project_id": project_id, "session_type": "operational", "client_capture_id": "bench"}
    rejected = client.post(
        "/sessions", json={**body, "started_at": EARLY}, headers=admin_auth_headers
    )
    assert rejected.status_code == 422, rejected.text

    body["started_at"] = "2020-01-02T00:00:00+02:00"
    saved = client.post("/sessions", json=body, headers=admin_auth_headers)
    assert saved.status_code == 201, saved.text
    session = saved.json()["data"]
    assert session["started_at"] == "2020-01-01T22:00:00Z"
    sessions = client.get(
        "/sessions", params={"project_id": project_id}, headers=admin_auth_headers
    )
    assert sessions.json()["data"] == [session]


def test_invalid_supervision_end_preserves_the_active_relationship(
    client: TestClient, admin_auth_headers: dict[str, str], viewer_user
) -> None:
    headers = admin_auth_headers
    admin = client.get("/auth/me", headers=headers).json()["data"]["user_id"]
    edge = client.post(
        "/supervision-edges",
        headers=headers,
        json={"supervisor_user_id": admin, "supervisee_user_id": viewer_user.user_id},
    )
    assert edge.status_code == 201, edge.text
    relationship = edge.json()["data"]
    path = f"/supervision-edges/{relationship['edge_id']}"
    update = client.patch(path, headers=headers, json={"ended_at": LATE})
    assert update.status_code == 422, update.text
    assert client.get(path, headers=headers).json()["data"] == relationship
