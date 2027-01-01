"""A lost reply must leave an agent a safe way to find the saved replacement."""

import asyncio
from uuid import uuid4

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings
from lab_tracker.mcp_tools import read, write
from tests.support.drafts import create_draft_question, create_project

REPLACE = "lab_tracker_refactor_question"
HISTORY = "lab_tracker_list_question_refactors"


@pytest.fixture
def refactors(client, admin_auth_headers, monkeypatch):
    project = create_project(client, admin_auth_headers)
    source = create_draft_question(client, admin_auth_headers, project, "Original?")
    settings = MCPSettings(
        base_url="http://testserver", api_key=admin_auth_headers["Authorization"].split()[1]
    )

    def invoke(tool, *, damage=None, **arguments):
        def send(request):
            response = client.send(request)
            if damage is None:
                return response
            response.raise_for_status()
            return damage(response.json())

        def connect():
            return LabTrackerAPIClient(settings, transport=httpx.MockTransport(send))

        monkeypatch.setattr(read, "client_from_env", connect)
        monkeypatch.setattr(write, "client_from_env", connect)
        try:
            _, result = asyncio.run(mcp_server.server.call_tool(tool, arguments))
            return result.get("result", result)
        finally:
            read.close_cached_read_client()

    return source, invoke


@pytest.mark.parametrize(
    "fault",
    [
        "pending",
        "partial",
        "redirect",
        "unreadable",
        "lost",
        "server-error",
        "source",
        "project",
        "replacement",
        "supersession",
        "receipt",
        "selection",
        "hypothesis",
        "parents",
        "snapshot-text",
        "text",
        "reason",
        "snapshot",
        "missing",
    ],
)
def test_uncertain_refactor_recovers_the_saved_replacement_without_a_second_write(
    refactors, fault, client, admin_auth_headers
):
    source, invoke = refactors
    wrong = str(uuid4())

    def damage(reply):
        if fault == "lost":
            raise httpx.ReadTimeout("lost reply")
        if fault == "unreadable":
            return httpx.Response(201, content=b"{")
        data = reply["data"]
        change = data["refactor"]
        if fault == "source":
            data["source_question"]["question_id"] = wrong
        elif fault == "project":
            data["replacement_question"]["project_id"] = wrong
        elif fault == "replacement":
            data["replacement_question"]["question_id"] = wrong
        elif fault == "supersession":
            data["source_question"]["superseded_by_question_id"] = wrong
        elif fault == "receipt":
            change["source_question_id"] = wrong
        elif fault == "selection":
            change["relationship_changes"]["child_question_ids_reparented"] = [wrong]
        elif fault == "hypothesis":
            data["replacement_question"]["hypothesis"] = "Unconfirmed"
        elif fault == "parents":
            data["replacement_question"]["parent_question_ids"] = [wrong]
        elif fault == "snapshot-text":
            change["replacement_snapshot"]["text"] = "Stale question?"
        elif fault == "text":
            data["replacement_question"]["text"] = "Unrelated question?"
        elif fault == "reason":
            change["reason"] = "Wrong decision"
        elif fault == "snapshot":
            change["replacement_snapshot"]["question_id"] = wrong
        elif fault == "missing":
            del data["refactor"]
        status = {"pending": 202, "partial": 206, "redirect": 307, "server-error": 503}.get(
            fault, 201
        )
        return httpx.Response(status, json=reply)

    result = invoke(
        REPLACE,
        question_id=source.upper(),
        replacement_text="Revised?",
        reason="Clarify",
        damage=damage,
    )
    assert result.get("error") and result.get("data") is None
    assert wrong not in str(result)
    action = result["next_action"]
    assert action["tool"] == HISTORY
    assert action["arguments"]["question_id"].lower() == source
    [event] = invoke(action["tool"], **action["arguments"])["data"]
    saved = client.get(f"/questions/{source}", headers=admin_auth_headers).json()["data"]
    assert event["replacement_question_id"] == saved["superseded_by_question_id"]
    assert event["replacement_snapshot"]["text"] == "Revised?"
    assert event["reason"] == "Clarify"


@pytest.mark.parametrize(
    "fault", ["other", "mixed", "snapshot", "duplicate", "short", "missing", "follow-up"]
)
def test_history_only_shows_changes_to_or_from_the_selected_question(refactors, fault):
    source, invoke = refactors

    def replace(question, text):
        saved = invoke(REPLACE, question_id=question, replacement_text=text, reason="Clarify")
        return saved["data"]["replacement_question"]["question_id"]

    middle = replace(source, "Revised?")
    latest = replace(middle, "Updated?")
    wrong = str(uuid4())

    def damage(reply):
        rows = reply["data"]
        if fault == "other":
            for key in ("source", "replacement"):
                rows[0][key + "_question_id"] = str(uuid4())
                rows[0][key + "_snapshot"]["question_id"] = rows[0][key + "_question_id"]
        elif fault == "mixed":
            rows[0]["project_id"] = wrong
        elif fault == "snapshot":
            rows[1]["source_snapshot"]["project_id"] = wrong
        elif fault == "duplicate":
            rows[1] = rows[0]
        elif fault == "short":
            rows.pop()
        elif fault == "missing":
            del reply["data"]
        else:
            reply["next_action"] = {"tool": HISTORY, "arguments": {"question_id": wrong}}
        return httpx.Response(200, json=reply)

    result = invoke(HISTORY, question_id=middle, damage=damage)
    assert result.get("error", {}).get("code") == "invalid_response"
    assert result["data"] is None
    assert wrong not in str(result)
    events = [
        invoke(HISTORY, question_id=middle.upper(), limit=1, offset=i)["data"][0] for i in (0, 1)
    ]
    assert {(r["source_question_id"], r["replacement_question_id"]) for r in events} == {
        (source, middle),
        (middle, latest),
    }
