"""Decision context through the registered tool, including viewer and time limits."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from lab_tracker.auth import utc_now
from lab_tracker.decision_context_constants import TASK_KIND_VALUES
from lab_tracker.mcp_api_client import (
    LabTrackerAPIClient,
    LabTrackerAPIValidationError,
    MCPSettings,
)
from lab_tracker.mcp_tools import read as read_tools
from tests.support.mcp import _json_response, call_data_tool, call_tool

AUTHOR_ID = "123e4567-e89b-12d3-a456-426614174000"
FAR_FUTURE = "2999-01-01T00:00:00+00:00"


def _capturing_client(bodies: list[dict[str, object]]) -> LabTrackerAPIClient:
    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {}, "meta": {}})

    return LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )


def test_get_decision_context_docstring_lists_all_task_kinds() -> None:
    doc = read_tools.lab_tracker_get_decision_context.__doc__ or ""
    for value in TASK_KIND_VALUES:
        assert value in doc, f"task_kind {value!r} missing from get_decision_context docstring"


def test_tool_forwards_created_by_since_until(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict[str, object]] = []
    api_client = _capturing_client(bodies)
    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: api_client)
    try:
        payload = read_tools.lab_tracker_get_decision_context(
            task_kind="progress_review",
            query="What did Alice do since the last meeting?",
            project_id=str(uuid.UUID(int=7)),
            created_by=AUTHOR_ID,
            since="2025-07-01T00:00:00Z",
            until="2025-07-31T23:59:59+00:00",
        )
    finally:
        read_tools.close_cached_read_client()

    assert "error" not in payload, payload
    assert bodies[0]["created_by"] == AUTHOR_ID
    assert bodies[0]["since"] == "2025-07-01T00:00:00+00:00"
    assert bodies[0]["until"] == "2025-07-31T23:59:59+00:00"


def test_client_omits_absent_scope_filters() -> None:
    bodies: list[dict[str, object]] = []
    api_client = _capturing_client(bodies)
    try:
        api_client.get_decision_context(task_kind="summary", query="state")
    finally:
        api_client.close()

    for key in ("created_by", "since", "until"):
        assert bodies[0].get(key) is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"created_by": "alice"}, "created_by must be a Lab Tracker UUID"),
        ({"since": "last tuesday"}, "since must be an ISO 8601 datetime"),
        ({"until": "2025-13-01"}, "until must be an ISO 8601 datetime"),
        (
            {"since": "2025-08-01T00:00:00+00:00", "until": "2025-07-01T00:00:00+00:00"},
            "since must not be later than until",
        ),
    ],
)
def test_client_rejects_invalid_scope_before_transport(
    kwargs: dict[str, str], message: str
) -> None:
    bodies: list[dict[str, object]] = []
    api_client = _capturing_client(bodies)
    try:
        with pytest.raises(LabTrackerAPIValidationError, match=message):
            api_client.get_decision_context(task_kind="progress_review", query="q", **kwargs)
    finally:
        api_client.close()
    assert bodies == []


def test_tool_returns_structured_error_for_invalid_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_client = _capturing_client([])
    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: api_client)
    try:
        payload = read_tools.lab_tracker_get_decision_context(
            task_kind="progress_review",
            query="q",
            created_by="not-a-uuid",
        )
    finally:
        read_tools.close_cached_read_client()

    assert payload["error"]["code"] == "validation_error"
    assert "created_by" in payload["error"]["message"]


def test_progress_review_through_mcp_is_person_and_window_scoped(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    ask,
) -> None:
    project_id = client.post(
        "/projects", json={"name": "MCP briefing project"}, headers=admin_auth_headers
    ).json()["data"]["project_id"]
    note_response = client.post(
        "/notes",
        json={"project_id": project_id, "raw_content": "Ran the odor control."},
        headers=admin_auth_headers,
    )
    assert note_response.status_code == 201, note_response.text
    note_id = note_response.json()["data"]["note_id"]
    author = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]

    def briefing(**scope: str):
        payload = ask(
            "lab_tracker_get_decision_context",
            task_kind="progress_review",
            query="What did this person do since the last meeting?",
            project_id=project_id,
            **scope,
        )
        assert "error" not in payload, payload
        # A filter can empty the packet, but the project has a record, so the
        # overview read that confirms emptiness must not suggest Orient.
        assert payload["next_action"].get("action") != "suggest_orientation_checkpoint"
        data = payload["data"]
        assert isinstance(data, dict)
        return data

    in_window = briefing(created_by=author, since="2025-07-01T00:00:00+00:00")
    after_window = briefing(created_by=author, since=FAR_FUTURE)
    other_person = briefing(created_by=str(uuid.UUID(int=99)))

    assert note_id in {note["note_id"] for note in in_window["notes"]}
    assert after_window["notes"] == []
    assert other_person["notes"] == []


def test_decision_context_posts_to_api_route() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/assistant/decision-context"
        assert request.headers["x-labtracker-surface"] == "mcp"
        body = json.loads(request.content.decode("utf-8"))
        assert body == {
            "task_kind": "research_writing",
            "query": "baseline controls",
            "project_id": "project-1",
            "limit": 5,
        }
        return _json_response(
            200,
            {
                "data": {
                    "task_kind": "research_writing",
                    "query": "baseline controls",
                },
                "meta": {"limit": 5},
            },
        )

    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.get_decision_context(
            task_kind="research_writing",
            query="baseline controls",
            project_id="project-1",
            limit=5,
        )
    finally:
        client.close()

    assert payload["data"]["task_kind"] == "research_writing"
    assert len(requests) == 1


def test_read_only_viewer_lpat_reaches_decision_context_through_mcp_tool(
    client: TestClient,
    scoped_project_member,
) -> None:
    issued = client.post(
        "/auth/tokens",
        json={
            "label": "MCP decision context",
            "role": "viewer",
            "read_only": True,
            "scope": "all",
            "expires_at": (utc_now() + timedelta(days=7)).isoformat(),
        },
        headers=scoped_project_member.member_headers,
    )
    assert issued.status_code == 201, issued.text
    issued_token = issued.json()["data"]
    assert issued_token["role"] == "viewer"
    assert issued_token["read_only"] is True
    assert issued_token["scope"] == "all"
    token = {"Authorization": f"Bearer {issued_token['secret']}"}
    args = {"task_kind": "summary", "query": "MCP scoped context"}
    payload = call_data_tool(
        client,
        token,
        "lab_tracker_get_decision_context",
        project_id=scoped_project_member.visible_project_id,
        **args,
    )
    assert (
        payload["data"]["scope"]["project"]["project_id"]
        == scoped_project_member.visible_project_id
    )
    assert payload["next_action"]["action"] == "suggest_orientation_checkpoint"
    assert "View project orientation" in payload["next_action"]["reason"]

    denied = call_tool(
        client,
        token,
        "lab_tracker_get_decision_context",
        project_id=scoped_project_member.hidden_project_id,
        **args,
    )
    assert denied["error"]["status_code"] == 403
    assert denied["data"] is None


def test_decision_context_returns_unavailable_when_api_read_fails() -> None:
    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: _json_response(503, {"error": {"message": "offline"}})
        ),
    )

    try:
        payload = client.get_decision_context(
            task_kind="research_writing",
            query="baseline",
            project_id="project-1",
        )
    finally:
        client.close()

    assert payload["error"]["code"] == "lab_tracker_unavailable"
    assert payload["error"]["message"].startswith("Lab Tracker unavailable")
    assert payload["next_action"]["action"] == "proceed_without_graph_context"
    assert "offline" in payload["error"]["detail"]


def test_decision_context_preserves_validation_error_details() -> None:
    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: _json_response(
                422,
                {
                    "error": {
                        "code": "request_validation_error",
                        "message": "Request validation failed.",
                        "issues": [{"field": "limit", "message": "Input should be <= 50"}],
                    }
                },
            )
        ),
    )

    try:
        with pytest.raises(LabTrackerAPIValidationError) as exc_info:
            client.get_decision_context(
                task_kind="research_writing",
                query="baseline",
                project_id="project-1",
            )
    finally:
        client.close()

    exc = exc_info.value
    assert exc.status_code == 422
    assert exc.code == "request_validation_error"
    assert exc.issues == [{"field": "limit", "message": "Input should be <= 50"}]
    assert "limit: Input should be <= 50" in str(exc)
