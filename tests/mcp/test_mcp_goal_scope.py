"""Check goal lists and ranked questions at the registered MCP and Python client boundaries."""

import httpx
import pytest

from lab_tracker_client import LabTracker, LTAPIError
from tests.support.mcp_project_reads import OTHER_ID, PROJECT_ID
from tests.support.mcp_project_reads import call as call

QUESTION = "dce94fc7-4bb4-4ba4-b5d9-42d0fda3878f"


def _answers(foreign=None, *, malformed=None):
    """One stale response can expose a question or silently remove it from the ranking."""

    def respond(request):
        source = request.url.path.rsplit("/", 1)[-1]
        project = OTHER_ID if source == foreign else PROJECT_ID
        records = {
            "goals": {
                "goal_id": "goal",
                "status": "planned",
                "project_id": project,
                "title": "Plan",
                "links": [{"target": {"entity_type": "question", "entity_id": QUESTION}}],
            },
            "questions": {
                "question_id": QUESTION,
                "status": "active",
                "project_id": project,
                "text": "Run controls?",
            },
            "claims": {
                "claim_id": "claim",
                "status": "supported",
                "project_id": project,
                "answers_question_ids": [QUESTION] if foreign == "claims" else [],
            },
        }
        row = records[source]
        items = [row] if request.url.params.get("status", row["status"]) == row["status"] else []
        if source == malformed and items:
            items.append(None)
        offset = int(request.url.params.get("offset", 0))
        meta = {"total": len(items), "offset": offset, "limit": 200}
        return httpx.Response(200, json={"data": items[offset:], "meta": meta})

    return respond


@pytest.mark.parametrize("foreign", ["goals", "questions", "claims"])
@pytest.mark.parametrize("surface", ["mcp", "sdk"])
def test_mixed_rankings_cannot_recommend_a_foreign_question_or_mark_local_work_done(
    call, surface, foreign
):
    respond = _answers(foreign)
    if surface == "mcp":
        result = call("lab_tracker_next_questions", response=respond)
        assert result.get("error", {}).get("code") == "project_mismatch"
        assert not result.get("data")
        assert OTHER_ID not in str(result)
        assert "Run controls?" not in str(result)
    else:
        with LabTracker(
            base_url="http://testserver", transport=httpx.MockTransport(respond)
        ) as sdk:
            with pytest.raises(LTAPIError, match="different project") as caught:
                sdk.next_questions(project_id=PROJECT_ID)
            assert OTHER_ID not in str(caught.value)


@pytest.mark.parametrize("tool", ["lab_tracker_list_goals", "lab_tracker_list_node_goals", "sdk"])
def test_goal_list_does_not_show_a_different_projects_private_goals(call, tool):
    respond = _answers("goals")
    if tool == "sdk":
        with LabTracker(
            base_url="http://testserver", transport=httpx.MockTransport(respond)
        ) as sdk, pytest.raises(LTAPIError, match="different project"):
            sdk.list_goals(project_id=PROJECT_ID)
        return
    options = (
        {}
        if tool == "lab_tracker_list_goals"
        else {"entity_type": "question", "entity_id": QUESTION}
    )
    result = call(tool, response=respond, **options)
    assert result.get("error", {}).get("code") == "project_mismatch"
    assert OTHER_ID not in str(result)


def test_shared_goal_remains_visible_but_ranks_only_the_selected_projects_work(
    call, client, admin_auth_headers
):
    def create(path, **fields):
        result = client.post(path, headers=admin_auth_headers, json=fields)
        assert result.status_code == 201, result.text
        return result.json()["data"]

    projects = [create("/projects", name=name)["project_id"] for name in ("A", "B")]
    questions = [
        create(
            "/questions",
            project_id=project,
            text=f"Measure {name}?",
            question_type="descriptive",
            status="active",
        )["question_id"]
        for project, name in zip(projects, ("A", "B"), strict=True)
    ]
    goal = create(
        "/goals",
        title="Shared plan",
        goal_type="grant",
        status="planned",
        links=[
            {"entity_type": "project", "entity_id": project, "relation": "contributes_to"}
            for project in projects
        ]
        + [
            {"entity_type": "question", "entity_id": question, "relation": "addresses"}
            for question in questions
        ],
    )
    for project, question in zip(projects, questions, strict=True):
        options = {"project_id": project, "server": (client, admin_auth_headers)}
        [listed] = call("lab_tracker_list_goals", **options)["data"]
        assert listed["goal_id"] == goal["goal_id"]
        [linked] = call(
            "lab_tracker_list_node_goals", entity_type="question", entity_id=question, **options
        )["data"]
        assert linked["goal_id"] == goal["goal_id"]
        ranking = call("lab_tracker_next_questions", **options)
        [next_item] = ranking["data"]
        assert next_item["question"]["question_id"] == question
        assert ranking["next_action"]["arguments"]["project_id"] == project


@pytest.mark.parametrize("source", ["goals", "questions", "claims"])
def test_a_damaged_page_cannot_be_mistaken_for_an_empty_or_complete_ranking(call, source):
    reply = call("lab_tracker_next_questions", response=_answers(malformed=source))
    assert reply.get("error", {}).get("code") == "invalid_response"
    assert not reply.get("data")
    assert "Run controls?" not in str(reply)


@pytest.mark.parametrize("tool", ["lab_tracker_list_goals", "lab_tracker_list_node_goals"])
def test_goal_follow_up_cannot_switch_the_selected_project(call, tool):
    options = (
        {}
        if tool == "lab_tracker_list_goals"
        else {"entity_type": "question", "entity_id": QUESTION}
    )
    reply = {
        "data": [{"title": "Shared plan", "project_id": None}],
        "next_action": {
            "tool": "lab_tracker_next_questions",
            "arguments": {"project_id": OTHER_ID},
        },
    }
    denied = call(tool, response=reply, **options)
    assert denied.get("error", {}).get("code") == "project_mismatch"
    assert OTHER_ID not in str(denied)
    reply["next_action"]["arguments"]["project_id"] = PROJECT_ID.upper()
    listed = call(tool, response=reply, **options)
    assert listed["data"] == reply["data"]
    assert listed["next_action"] == reply["next_action"]
