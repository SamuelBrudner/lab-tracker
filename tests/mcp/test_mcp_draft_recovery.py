"""Review a saved draft before repeating a delegated decision with a lost reply."""

import asyncio
from uuid import uuid4

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.auth import PAT_SCOPE_GRAPH_CURATE
from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings
from lab_tracker.mcp_tools import read, write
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

READ = "lab_tracker_get_graph_draft"
ACCEPT = "lab_tracker_accept_graph_draft_operations"
COMMIT = "lab_tracker_commit_graph_draft"


@pytest.fixture
def review(client, admin_auth_headers, monkeypatch):
    project, note, question = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note,
        curation_patch(question_operation(project), link_note_operation(note, question)),
    )
    grant_curation(client, admin_auth_headers, project, "full")
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)
    settings = MCPSettings(base_url="http://testserver", api_key=token["Authorization"].split()[1])

    def invoke(tool, *, damage=None, **kwargs):
        def serve(request):
            response = client.send(request)
            if damage is None:
                return response
            response.raise_for_status()
            return damage(response.json())

        def connect():
            return LabTrackerAPIClient(settings, transport=httpx.MockTransport(serve))

        monkeypatch.setattr(read, "client_from_env", connect)
        monkeypatch.setattr(write, "client_from_env", connect)
        try:
            args = {"change_set_id": draft["change_set_id"].upper(), **kwargs}
            _, result = asyncio.run(mcp_server.server.call_tool(tool, args))
            return result.get("result", result)
        finally:
            read.close_cached_read_client()

    return draft, invoke


@pytest.mark.parametrize(
    "fault", ["draft", "operation", "duplicate", "omitted", "follow-up", "malformed"]
)
def test_cannot_review_another_draft_or_an_incomplete_proposal_list(review, fault):
    draft, invoke = review
    other = str(uuid4())

    def damage(reply):
        data = reply["data"]
        data["summary"] = "Wrong review"
        operations = data["operations"]
        if fault == "draft":
            data["change_set_id"] = other
        elif fault == "operation":
            operations[1]["change_set_id"] = other
        elif fault == "malformed":
            operations[1] = None
        elif fault == "duplicate":
            operations[1] = operations[0]
        elif fault == "omitted":
            operations.pop()
        else:
            reply["next_action"] = {"tool": COMMIT, "arguments": {"change_set_id": other}}
        return httpx.Response(200, json=reply)

    failed = invoke(READ, damage=damage)
    assert failed.get("error", {}).get("code") == "invalid_response"
    assert "Wrong review" not in str(failed)
    assert other not in str(failed)
    recovered = invoke(READ)["data"]
    assert recovered["change_set_id"] == draft["change_set_id"]
    assert recovered["operations"] == draft["operations"]


@pytest.mark.parametrize("fault", ["draft", "duplicate", "partial", "lost", "unreadable"])
def test_second_uncertain_reply_keeps_the_first_decision_and_points_back_to_review(
    review, client, admin_auth_headers, fault
):
    draft, invoke = review
    change = draft["change_set_id"]
    operations = operations_by_semantic(draft)
    first = operations["link_note_to_question"]["operation_id"]
    second = operations["suggest_new_question"]["operation_id"]

    def damage(reply):
        data = reply["data"]
        decision = operations_by_semantic(data)["suggest_new_question"]
        if decision["status"] != "accepted":
            return httpx.Response(200, json=reply)
        data["summary"] = "Unverified proposal"
        if fault == "draft":
            data["change_set_id"] = str(uuid4())
        elif fault == "duplicate":
            data["operations"] = [decision, {**decision, "status": "proposed"}]
        elif fault == "unreadable":
            return httpx.Response(200, content=b"{")
        elif fault == "lost":
            raise httpx.ReadTimeout("Reply lost")
        return httpx.Response(206 if fault == "partial" else 200, json=reply)

    result = invoke(ACCEPT, operation_ids=[first, second], damage=damage)
    assert result["data"]["accepted"] == [first]
    [unconfirmed] = result["data"]["refused"]
    assert unconfirmed["operation_id"] == second
    assert unconfirmed["code"] == "acceptance_unconfirmed"
    assert "Unverified proposal" not in str(result)
    assert result["next_action"]["tool"] == READ
    assert result["next_action"]["arguments"]["change_set_id"].lower() == change

    saved = read_draft(client, admin_auth_headers, change)
    assert [op["status"] for op in saved["operations"]] == ["accepted", "accepted"]
    assert invoke(READ)["data"]["operations"] == saved["operations"]


@pytest.mark.parametrize("fault", ["other-draft", "pending", "redirect", "not-committed"])
def test_a_damaged_write_reply_can_be_recovered_without_repeating_the_write(
    review, client, admin_auth_headers, fault
):
    draft, invoke = review
    change = draft["change_set_id"]
    committing = fault == "not-committed"
    if committing:
        assert invoke(ACCEPT)["data"]["change_set_id"] == change

    def damage(reply):
        data = reply["data"]
        data["summary"] = "Unexpected reply"
        if fault == "other-draft":
            data["change_set_id"] = str(uuid4())
        if committing:
            data["status"] = "ready"
        return httpx.Response({"pending": 202, "redirect": 307}.get(fault, 200), json=reply)

    result = (
        invoke(COMMIT, damage=damage, message="Reviewed the proposal")
        if committing
        else invoke(ACCEPT, damage=damage)
    )
    assert result.get("error", {}).get("code") == "invalid_response"
    assert "Unexpected reply" not in str(result)
    assert result["next_action"]["tool"] == READ
    assert result["next_action"]["arguments"]["change_set_id"].lower() == change
    saved = read_draft(client, admin_auth_headers, change)
    recovered = invoke(READ)["data"]
    assert recovered["operations"] == saved["operations"]
    if committing:
        assert recovered["status"] == "committed"
        assert recovered["commit_message"] == "Reviewed the proposal"
    else:
        assert all(op["status"] == "accepted" for op in recovered["operations"])


def test_repeated_selection_has_one_decision_per_proposal(review):
    draft, invoke = review
    operation = draft["operations"][0]["operation_id"]
    reported = invoke(ACCEPT, operation_ids=[operation.upper(), operation])["data"]
    assert reported["accepted"] == [operation.upper()]
    assert reported["refused"] == []
    [selected, other] = invoke(READ)["data"]["operations"]
    assert selected["status"] == "accepted"
    assert other["status"] == "proposed"
