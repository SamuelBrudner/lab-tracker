"""Goal tools confirm saved edits and guide users back to the original record."""

import asyncio
from uuid import uuid4

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings
from lab_tracker.mcp_tools import read, write
from tests.support.drafts import create_draft_question, create_project

CREATE = "lab_tracker_create_goal"
GET = "lab_tracker_get_goal"
UPDATE = "lab_tracker_update_goal"
LINK = "lab_tracker_link_node_to_goal"


@pytest.fixture
def goals(client, admin_auth_headers, monkeypatch):
    project = create_project(client, admin_auth_headers)
    question = create_draft_question(client, admin_auth_headers, project, "Which design?")
    settings = MCPSettings(
        base_url="http://testserver", api_key=admin_auth_headers["Authorization"].split()[1]
    )

    def invoke(tool, *, fault=None, **arguments):
        def send(request):
            response = client.send(request)
            if fault is None:
                return response
            response.raise_for_status()
            if fault == "lost":
                raise httpx.ReadError("Reply lost")
            if fault == "pending":
                return httpx.Response(202, json=response.json())
            if fault == "unreadable":
                return httpx.Response(response.status_code, text="No JSON")
            payload = response.json()
            fault(payload["data"])
            return httpx.Response(response.status_code, json=payload)

        def connect():
            return LabTrackerAPIClient(settings, transport=httpx.MockTransport(send))

        monkeypatch.setattr(read, "client_from_env", connect)
        monkeypatch.setattr(write, "client_from_env", connect)
        try:
            _, result = asyncio.run(mcp_server.server.call_tool(tool, arguments))
            return result.get("result", result)
        finally:
            read.close_cached_read_client()

    return project, question, invoke


@pytest.mark.parametrize("fault", ["lost", "pending", "unreadable", "project", "title"])
def test_uncertain_creation_returns_to_the_requested_project(goals, fault):
    project, _, invoke = goals
    wrong = str(uuid4())
    damage = {
        "project": lambda row: row.update(project_id=wrong),
        "title": lambda row: row.update(title="Someone else's plan"),
    }
    result = invoke(
        CREATE,
        project_id=project.upper(),
        title="  New plan ",
        goal_type="paper",
        fault=damage.get(fault, fault),
    )
    assert result.get("error") and not result.get("data")
    assert wrong not in str(result)
    action = result["next_action"]
    assert action["tool"] == "lab_tracker_list_goals"
    assert action["arguments"]["project_id"].lower() == project
    [saved] = invoke(action["tool"], **action["arguments"])["data"]
    assert saved["title"] == "New plan"


@pytest.mark.parametrize(
    "tool, field",
    [
        (GET, "goal_id"),
        (GET, "foreign_link"),
        (UPDATE, "goal_id"),
        (UPDATE, "target_date"),
        (UPDATE, "title"),
        (UPDATE, "lost"),
        (LINK, "goal_id"),
        (LINK, "target"),
        (LINK, "link_status"),
        (LINK, "slot"),
        (LINK, "lost"),
    ],
)
def test_wrong_goal_or_link_cannot_confirm_a_save_or_redirect_a_read(goals, tool, field):
    project, question, invoke = goals
    wrong = str(uuid4())
    goal = invoke(
        CREATE,
        project_id=project,
        title=" Plan ",
        goal_type=" PAPER ",
        target_date="2030-02-01",
        attributes={"target_venue": "Journal"},
    )["data"]
    goal_id = goal["goal_id"]
    link = dict(
        entity_type="question",
        entity_id=question,
        relation="addresses",
        slot=" Fig 1 ",
        link_status="committed",
    )
    if tool == GET:
        assert invoke(LINK, goal_id=goal_id, **link)["data"]["slot"] == "Fig 1"

    def damage(row):
        if field == "foreign_link":
            row["links"][0]["goal_id"] = wrong
        elif field == "target":
            row["target"]["entity_id"] = wrong
        else:
            row[field] = {
                "target_date": "2030-02-01",
                "title": "Plan",
                "slot": "Fig 2",
                "link_status": "dropped",
            }.get(field, wrong)

    edits = {GET: {}, LINK: link, UPDATE: dict(title=" Revised ", clear_target_date=True)}
    result = invoke(
        tool, goal_id=goal_id.upper(), fault="lost" if field == "lost" else damage, **edits[tool]
    )
    assert result.get("error") and not result.get("data")
    assert wrong not in str(result)
    if tool == GET:
        return
    action = result["next_action"]
    assert action["tool"] == GET
    assert action["arguments"]["goal_id"].lower() == goal_id
    saved = invoke(action["tool"], **action["arguments"])["data"]
    assert saved["goal_id"] == goal_id
    assert saved["attributes"] == {"target_venue": "Journal"}
    if tool == UPDATE:
        assert saved["title"] == "Revised" and saved["target_date"] is None
    else:
        [linked] = saved["links"]
        assert linked["target"]["entity_id"] == question
        assert linked["slot"] == "Fig 1"
        assert linked["link_status"] == "committed"


def test_partial_edits_and_link_retries_keep_the_saved_reference_and_decision(goals):
    project, question, invoke = goals
    created = invoke(
        CREATE,
        project_id=project.upper(),
        title="  Manuscript ",
        goal_type=" PAPER ",
        summary="  Aims ",
        external_ref=" https://example.invalid/plan ",
        target_date="2030-01-01",
    )["data"]
    goal_id = created["goal_id"]
    updated = invoke(UPDATE, goal_id=goal_id, title=" Revised ", clear_target_date=True)["data"]
    assert updated["title"] == "Revised" and updated["target_date"] is None
    assert updated["external_ref"] == "https://example.invalid/plan"
    link = dict(goal_id=goal_id, entity_type="question", entity_id=question, relation="addresses")
    initial = invoke(LINK, **link, link_status=" DROPPED ")["data"]
    repeated = invoke(LINK, **link)["data"]
    assert initial["link_id"] == repeated["link_id"]
    assert repeated["link_status"] == "dropped"
    saved = invoke(GET, goal_id=goal_id.upper())["data"]
    assert saved["summary"] == "Aims"
    assert saved["title"] == "Revised"
    assert saved["links"] == [repeated]
