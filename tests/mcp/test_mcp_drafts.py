from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.auth import PAT_SCOPE_GRAPH_CURATE
from lab_tracker.mcp_tools import READ_TOOLS, WRITE_TOOLS, write
from tests.support.drafts import project_note_question
from tests.support.drafts_delegation import (
    curation_patch,
    draft_for_note,
    grant_curation,
    operations_by_semantic,
    question_operation,
    read_draft,
    token_headers,
)
from tests.support.drafts_patches import link_note_operation
from tests.support.mcp import (
    PROJECT_ID,
    _json_response,
    mcp_client,
)

NOTE_ID = "99999999-9999-4999-8999-999999999999"


def test_client_request_graph_draft_posts_to_note_route() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path == f"/notes/{NOTE_ID}/graph-drafts":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"mode": "image_only", "user_hint": "focus on the axis labels"}
            return _json_response(201, {"data": {"change_set_id": "cs-1", "status": "ready"}})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        payload = client.request_graph_draft(
            note_id=NOTE_ID, mode="image_only", user_hint="focus on the axis labels"
        )
        # Batch drafting is not a note-scoped mode; refused before any request.
        with pytest.raises(mcp_server.LabTrackerAPIError, match="Allowed graph draft mode"):
            client.request_graph_draft(note_id=NOTE_ID, mode="graph_batch")
        with pytest.raises(mcp_server.LabTrackerAPIValidationError, match="note_id"):
            client.request_graph_draft(note_id="../graph-drafts")
    finally:
        client.close()

    assert payload == {"data": {"change_set_id": "cs-1", "status": "ready"}}
    assert [request.url.path for request in requests] == [f"/notes/{NOTE_ID}/graph-drafts"]


def test_client_list_my_drafts_sends_mine_true() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_response(200, {"data": [], "meta": {"total": 0}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        client.list_my_drafts()
        client.list_my_drafts(status="ready", project_id=PROJECT_ID, limit=10)
        with pytest.raises(mcp_server.LabTrackerAPIError, match="Allowed draft statuses"):
            client.list_my_drafts(status="pending")
        with pytest.raises(mcp_server.LabTrackerAPIValidationError, match="project_id"):
            client.list_my_drafts(project_id="not-a-uuid")
    finally:
        client.close()

    assert [request.url.path for request in requests] == ["/batches", "/batches"]
    assert dict(requests[0].url.params) == {"mine": "true", "limit": "200", "offset": "0"}
    assert dict(requests[1].url.params) == {
        "mine": "true",
        "status": "ready",
        "project_id": PROJECT_ID,
        "limit": "10",
        "offset": "0",
    }


def test_client_create_calls_forward_origin_only_when_given() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return _json_response(201, {"data": {}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        client.create_note(project_id="project-1", raw_content="capture", origin="ai_executed")
        client.create_note(project_id="project-1", raw_content="capture")
        client.create_question(project_id=PROJECT_ID, text="Which?", origin="user")
        client.create_goal(
            project_id=PROJECT_ID, goal_type="paper", title="Goal", origin="ai_executed"
        )
        client.record_evidence_bundle(
            project_id=PROJECT_ID,
            source_note={"kind": "create", "raw_content": "n"},
            origin="ai_executed",
        )
        with pytest.raises(mcp_server.LabTrackerAPIError, match="Allowed origin"):
            client.create_note(project_id="project-1", raw_content="capture", origin="ai_suggested")
    finally:
        client.close()

    assert bodies[0]["origin"] == "ai_executed"
    assert "origin" not in bodies[1]
    assert bodies[2]["origin"] == "user"
    assert bodies[3]["origin"] == "ai_executed"
    assert bodies[4]["origin"] == "ai_executed"
    assert len(bodies) == 5


@pytest.mark.parametrize("reviewer", ["interactive", "full", "organize"])
def test_tool_reports_the_saved_decision_for_every_operation(
    client, admin_auth_headers, monkeypatch, reviewer
):
    project, note, question = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note,
        curation_patch(question_operation(project), link_note_operation(note, question)),
    )
    change = draft["change_set_id"]
    operations = operations_by_semantic(draft)
    link = operations["link_note_to_question"]["operation_id"]
    proposal = operations["suggest_new_question"]["operation_id"]
    headers = admin_auth_headers
    if reviewer != "interactive":
        grant_curation(client, headers, project, reviewer)
        headers = token_headers(client, headers, scope=PAT_SCOPE_GRAPH_CURATE)
    if reviewer != "organize":
        # The server records this edit but cannot accept a question without text.
        edited = client.patch(
            f"/graph-drafts/{change}/operations/{proposal}",
            json={"payload": {"project_id": project}},
            headers=admin_auth_headers,
        )
        assert edited.status_code == 200, edited.text

    monkeypatch.setattr(write, "client_from_env", lambda: mcp_client(client, headers))
    result = write.lab_tracker_accept_graph_draft_operations(change, [link, proposal])
    saved = read_draft(client, admin_auth_headers, change)
    decisions = {op["operation_id"]: op["status"] for op in saved["operations"]}
    assert decisions == {link: "accepted", proposal: "proposed"}
    assert result["data"]["accepted"] == [link]
    (reason,) = result["data"]["refused"]
    assert reason["operation_id"] == proposal
    if reviewer == "organize":
        assert reason["status_code"] == 403
        assert "does not admit" in reason["message"]
    else:
        assert "text" in reason["message"]
    assert result["data"]["change_set"]["operations"] == saved["operations"]
    assert result["next_action"]["tool"] == "lab_tracker_commit_graph_draft"


def test_omitting_the_selection_accepts_all_but_an_empty_list_changes_nothing(
    client, admin_auth_headers, monkeypatch
):
    project, note, _ = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client, admin_auth_headers, note, curation_patch(question_operation(project))
    )
    change = draft["change_set_id"]
    monkeypatch.setattr(write, "client_from_env", lambda: mcp_client(client, admin_auth_headers))
    empty = write.lab_tracker_accept_graph_draft_operations(change, [])
    assert empty["error"]["code"] == "validation_error"
    assert "at least one operation" in empty["error"]["message"]
    assert read_draft(client, admin_auth_headers, change)["operations"][0]["status"] == "proposed"
    write.lab_tracker_accept_graph_draft_operations(change)
    assert read_draft(client, admin_auth_headers, change)["operations"][0]["status"] == "accepted"


def test_draft_tool_hints_steer_a_curate_token_through_the_queue() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())
    tools_by_name = {tool.name: tool for tool in tools}
    listing = tools_by_name["lab_tracker_list_my_drafts"].description or ""
    assert "never accept or commit" in listing
    assert "delegated curation" in listing
    run_batch = tools_by_name["lab_tracker_run_graph_draft_batch"].description or ""
    assert "pending" in run_batch
    assert "lab_tracker_list_my_drafts" in run_batch
    # Capture-setup tips are advice for the person: report them, never act on them.
    get_draft = tools_by_name["lab_tracker_get_graph_draft"].description or ""
    assert "context_packet.capture_setup" in get_draft
    assert "never run" in get_draft


def test_request_graph_draft_tool_posts_and_hints_review_queue(monkeypatch) -> None:
    from lab_tracker.mcp_tools import write as write_tools

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_response(201, {"data": {"change_set_id": "cs-1", "status": "ready"}})

    api_client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(write_tools, "client_from_env", lambda: api_client)

    payload = write_tools.lab_tracker_request_graph_draft(NOTE_ID, user_hint="the y axis")

    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", f"/notes/{NOTE_ID}/graph-drafts")
    ]
    assert json.loads(requests[0].content) == {"mode": "graph_context", "user_hint": "the y axis"}
    assert payload["data"]["change_set_id"] == "cs-1"
    assert payload["next_action"]["tool"] == "lab_tracker_list_my_drafts"
    assert "never accept or commit" in payload["next_action"]["reason"]


def test_write_tools_forward_origin(monkeypatch) -> None:
    from lab_tracker.mcp_tools import write as write_tools

    captured: dict[str, dict] = {}

    class FakeClient:
        def create_note(self, **kwargs):
            captured["note"] = kwargs
            return {"data": {"note_id": "note-1"}}

        def create_question(self, **kwargs):
            captured["question"] = kwargs
            return {"data": {"question_id": "question-1"}}

        def close(self) -> None:
            return None

    monkeypatch.setattr(write_tools, "client_from_env", lambda: FakeClient())

    write_tools.lab_tracker_create_note(
        project_id="project-1", raw_content="capture", origin="ai_executed"
    )
    write_tools.lab_tracker_create_question(project_id="project-1", text="Which?")

    assert captured["note"]["origin"] == "ai_executed"
    assert captured["question"]["origin"] is None


def test_list_my_drafts_is_a_registered_read_tool() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())
    tool = {item.name: item for item in tools}["lab_tracker_list_my_drafts"]

    assert "lab_tracker_list_my_drafts" in {tool.__name__ for tool in READ_TOOLS}
    assert "lab_tracker_list_my_drafts" not in {tool.__name__ for tool in WRITE_TOOLS}
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is True
    draft_request = {item.name: item for item in tools}["lab_tracker_request_graph_draft"]
    assert draft_request.annotations is not None
    assert draft_request.annotations.readOnlyHint is False
    assert draft_request.annotations.destructiveHint is False


def test_list_my_drafts_tool_calls_batches_mine(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _json_response(200, {"data": [], "meta": {"total": 0}})

    api_client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: api_client)
    try:
        payload = read_tools.lab_tracker_list_my_drafts(status="ready")
    finally:
        read_tools.close_cached_read_client()

    assert [(request.method, request.url.path) for request in requests] == [("GET", "/batches")]
    assert dict(requests[0].url.params) == {
        "mine": "true",
        "status": "ready",
        "limit": "50",
        "offset": "0",
    }
    assert payload["data"] == []
    assert payload["next_action"]["tool"] == "lab_tracker_get_graph_draft"
    assert "person's action" in payload["next_action"]["reason"]
