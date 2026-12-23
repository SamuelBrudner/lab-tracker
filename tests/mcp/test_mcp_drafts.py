from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.auth import PAT_SCOPE_GRAPH_CURATE
from lab_tracker.mcp_tools import write
from tests.support.draft_reviews import review_walkthrough
from tests.support.drafts import create_project, project_note_question, stage_note
from tests.support.drafts_delegation import (
    curation_patch,
    draft_for_note,
    grant_curation,
    operations_by_semantic,
    question_operation,
    read_draft,
    token_headers,
)
from tests.support.drafts_patches import batch_patch, link_note_operation
from tests.support.drafts_providers import FakeBatchDraftClient, FakeDraftClient
from tests.support.mcp import (
    _json_response,
    call_data_tool,
    call_tool,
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


@pytest.mark.parametrize(
    ("filters", "message"),
    [
        ({"status": "pending"}, "Allowed draft statuses"),
        ({"project_id": "not-a-uuid"}, "project_id"),
    ],
)
def test_invalid_queue_filters_explain_the_error(client, admin_auth_headers, filters, message):
    result = call_tool(client, admin_auth_headers, "lab_tracker_list_my_drafts", **filters)
    assert result["data"] is None
    assert message in result["error"]["message"]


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


@pytest.mark.feature_reads
def test_personal_queue_opens_the_selected_batch_and_preserves_review_history(
    client, admin_auth_headers, ask
):
    previous = review_walkthrough(client, admin_auth_headers)
    project = create_project(client, admin_auth_headers)
    note = stage_note(client, admin_auth_headers, project, "Quick memo")
    client.app.state.graph_draft_client_factory = lambda settings: FakeBatchDraftClient(
        batch_patch(project)
    )
    batch = ask(
        "lab_tracker_run_graph_draft_batch", project_id=project, user_hint="Review the date"
    )["data"]
    queue = ask("lab_tracker_list_my_drafts", project_id=project)
    (listed,) = queue["data"]
    assert listed["change_set_id"] == batch["change_set_id"]
    assert queue["next_action"]["tool"] == "lab_tracker_get_graph_draft"
    assert "person's action" in queue["next_action"]["reason"]
    draft = ask(queue["next_action"]["tool"], change_set_id=listed["change_set_id"])["data"]
    assert draft["source_note_ids"] == [note]
    assert draft["context_packet"]["user_hint"] == "Review the date"
    assert draft["operations"][0]["semantic_type"] == "suggest_new_question"

    history = ask("lab_tracker_list_my_drafts", status="committed")
    (committed,) = history["data"]
    assert committed["change_set_id"] == previous.first_change_set_id
    assert ask("lab_tracker_list_my_drafts", status="committed", project_id=project)["data"] == []
    saved = ask("lab_tracker_get_graph_draft", change_set_id=committed["change_set_id"])["data"]
    assert saved["status"] == "committed"
    decisions = {op["operation_id"]: op for op in saved["operations"]}
    assert decisions[previous.rejected_operation_id]["status"] == "rejected"
    assert decisions[previous.edited_operation_id]["payload"]["metadata"]["reviewed"] is True


def test_delegated_commit_keeps_the_review_message_and_question_origin(client, admin_auth_headers):
    project, note, _ = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client, admin_auth_headers, note, curation_patch(question_operation(project))
    )
    change = draft["change_set_id"]
    grant_curation(client, admin_auth_headers, project, "full")
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)

    call_data_tool(client, token, "lab_tracker_accept_graph_draft_operations", change_set_id=change)
    call_data_tool(
        client,
        token,
        "lab_tracker_commit_graph_draft",
        change_set_id=change,
        message="Approved from field notes",
    )

    saved = read_draft(client, admin_auth_headers, change)
    assert saved["commit_message"] == "Approved from field notes"
    assert saved["status"] == "committed"
    question_id = saved["operations"][0]["result_entity_id"]
    question = client.get(f"/questions/{question_id}", headers=admin_auth_headers)
    assert question.status_code == 200, question.text
    assert question.json()["data"]["origin"] == "ai_suggested"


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


def test_note_draft_can_be_reopened_with_its_original_hint(client, admin_auth_headers, ask):
    project, note, _ = project_note_question(client, admin_auth_headers)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        curation_patch(question_operation(project))
    )
    payload = ask("lab_tracker_request_graph_draft", note_id=note, user_hint="the y axis")
    follow_up = payload["next_action"]
    assert follow_up["tool"] == "lab_tracker_get_graph_draft"
    draft = ask(follow_up["tool"], **follow_up["arguments"])["data"]
    assert draft["change_set_id"] == payload["data"]["change_set_id"]
    assert draft["draft_mode"] == "graph_context"
    assert draft["source_note_id"] == note
    assert draft["context_packet"]["user_hint"] == "the y axis"


def test_list_my_drafts_is_a_registered_read_tool() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())
    tool = {item.name: item for item in tools}["lab_tracker_list_my_drafts"]

    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is True
    draft_request = {item.name: item for item in tools}["lab_tracker_request_graph_draft"]
    assert draft_request.annotations is not None
    assert draft_request.annotations.readOnlyHint is False
    assert draft_request.annotations.destructiveHint is False


def test_quality_report_includes_reviews_created_at_or_after_the_cutoff(client, admin_auth_headers):
    walk = review_walkthrough(client, admin_auth_headers)

    def report(**bounds):
        result = call_data_tool(
            client,
            admin_auth_headers,
            "lab_tracker_draft_quality",
            project_id=walk.project_id,
            **bounds,
        )
        assert result["next_action"]["tool"] == "lab_tracker_graph_overview"
        assert result["data"]["project_id"] == walk.project_id
        return result["data"]

    full = report()
    [both] = full["groups"]
    assert both["change_set_count"] == full["change_set_count"] == 2
    assert {cell["semantic_type"]: cell["proposed"] for cell in full["cells"]} == {
        "suggest_new_question": 2,
        "link_note_to_question": 4,
    }

    recent = report(since=walk.second_created_at)
    [group] = recent["groups"]
    [cell] = recent["cells"]
    assert group["change_set_count"] == recent["change_set_count"] == 1
    assert group["clarification_request_count"] == 1
    assert cell["semantic_type"] == "link_note_to_question"
    assert cell["proposed"] == cell["accepted_bulk_accepted"] == 2
    assert cell["rejected"] == 0

    future = report(since="2999-01-01T00:00:00Z")
    assert future["change_set_count"] == 0
    assert future["groups"] == future["cells"] == []


def test_partial_draft_receipt_warns_before_repeating_a_write(monkeypatch):
    def incomplete_response(request):
        return _json_response(201, {"data": {"status": "ready"}})

    def connect():
        return mcp_server.LabTrackerAPIClient(
            mcp_server.MCPSettings(base_url="http://testserver"),
            transport=httpx.MockTransport(incomplete_response),
        )

    monkeypatch.setattr(write, "client_from_env", connect)
    _, body = asyncio.run(
        mcp_server.server.call_tool("lab_tracker_request_graph_draft", {"note_id": NOTE_ID})
    )
    result = body.get("result", body)
    assert result["data"]["status"] == "ready"
    assert result["next_action"]["tool"] is None
    assert "before retrying" in result["next_action"]["reason"]
