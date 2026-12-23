"""MCP next_questions paging and truncation reporting (review finding M33)."""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from lab_tracker import mcp_api_client
from lab_tracker.mcp_api_client import LabTrackerAPIClient, LabTrackerAPIError, MCPSettings
from lab_tracker_client import LabTracker
from tests.support.mcp import call_data_tool

PROJECT_ID = str(uuid.UUID(int=1))


def _page(rows: list[dict[str, object]], request: httpx.Request) -> httpx.Response:
    limit = int(request.url.params["limit"])
    offset = int(request.url.params["offset"])
    assert 1 <= limit <= 200, "the API rejects limits above 200"
    return httpx.Response(
        200,
        json={
            "data": rows[offset : offset + limit],
            "meta": {"limit": limit, "offset": offset, "total": len(rows)},
        },
    )


def _fixture_rows(
    *, question_count: int, claim_count: int
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    questions = [
        {
            "question_id": f"question-{index}",
            "project_id": PROJECT_ID,
            "text": f"Question {index}",
            "status": "active",
        }
        for index in range(question_count)
    ]
    goal_links = [
        {"entity_type": "question", "entity_id": row["question_id"], "link_status": "committed"}
        for row in questions
    ]
    goals = [
        {
            "goal_id": "goal-1",
            "project_id": PROJECT_ID,
            "title": "Paper",
            "status": "planned",
            "links": goal_links,
        }
    ]
    # Every claim answers the *first* question only once the newest claim is seen.
    claims = [
        {
            "claim_id": f"claim-{index}",
            "status": "supported",
            "answers_question_ids": ["question-0"] if index == claim_count - 1 else [],
        }
        for index in range(claim_count)
    ]
    return goals, questions, claims


def _transport(
    goals: list[dict[str, object]],
    questions: list[dict[str, object]],
    claims: list[dict[str, object]],
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/projects/{PROJECT_ID}/goals":
            status = request.url.params.get("status")
            return _page([row for row in goals if row["status"] == status], request)
        if path == "/questions":
            status = request.url.params.get("status")
            return _page([row for row in questions if row["status"] == status], request)
        if path == "/claims":
            status = request.url.params.get("status")
            return _page(
                [row for row in claims if status is None or row["status"] == status],
                request,
            )
        return httpx.Response(404, json={"error": {"message": "not found"}})

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("surface", ["mcp", "sdk"])
def test_next_questions_pages_past_the_200_row_api_cap(surface) -> None:
    goals, questions, claims = _fixture_rows(question_count=250, claim_count=250)
    transport = _transport(goals, questions, claims)
    client = (
        LabTrackerAPIClient(MCPSettings(base_url="http://testserver"), transport=transport)
        if surface == "mcp"
        else LabTracker(base_url="http://testserver", transport=transport)
    )
    try:
        payload = client.next_questions(project_id=PROJECT_ID, limit=20)
    finally:
        client.close()

    ranked_ids = {item["question"]["question_id"] for item in payload["data"]}
    # question-0 is answered by the newest (250th) claim, so it must not be ranked.
    assert "question-0" not in ranked_ids
    # Every other question beyond row 200 is still a candidate.
    assert payload["meta"]["total_candidates"] == 249
    if surface == "mcp":
        assert payload["meta"]["inputs_truncated"] is False
        assert payload["meta"]["truncated_inputs"] == []


def test_next_questions_reports_truncated_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_api_client, "NEXT_QUESTIONS_MAX_ROWS_PER_LIST", 3)
    goals, questions, claims = _fixture_rows(question_count=5, claim_count=4)
    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"), transport=_transport(goals, questions, claims)
    )
    try:
        payload = client.next_questions(project_id=PROJECT_ID)
    finally:
        client.close()

    assert payload["meta"]["inputs_truncated"] is True
    truncated = {entry["list"]: entry for entry in payload["meta"]["truncated_inputs"]}
    assert truncated["questions"] == {
        "list": "questions",
        "project_id": PROJECT_ID,
        "status": "active",
        "fetched": 3,
        "total": 5,
        "reason": "row_cap",
    }
    assert truncated["claims"]["fetched"] == 3
    assert truncated["claims"]["total"] == 4
    assert "goals" not in truncated


def test_next_questions_requires_list_totals() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(LabTrackerAPIError, match="meta.total"):
            client.next_questions(project_id=PROJECT_ID)
    finally:
        client.close()


def test_next_questions_reports_a_list_that_shrank_while_paging() -> None:
    goals, questions, claims = _fixture_rows(question_count=3, claim_count=1)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/projects/{PROJECT_ID}/goals":
            status = request.url.params.get("status")
            return _page([row for row in goals if row["status"] == status], request)
        if path == "/questions":
            # Two rows were deleted after the total was counted: the next page is
            # empty although fewer than meta.total rows were read.
            if request.url.params.get("status") != "active":
                return _page([], request)
            offset = int(request.url.params["offset"])
            return httpx.Response(
                200,
                json={
                    "data": questions[offset:],
                    "meta": {"limit": 200, "offset": offset, "total": len(questions) + 2},
                },
            )
        if path == "/claims":
            return _page(claims, request)
        return httpx.Response(404, json={"error": {"message": "not found"}})

    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        payload = client.next_questions(project_id=PROJECT_ID)
    finally:
        client.close()

    assert payload["meta"]["inputs_truncated"] is True
    assert payload["meta"]["truncated_inputs"] == [
        {
            "list": "questions",
            "project_id": PROJECT_ID,
            "status": "active",
            "fetched": 3,
            "total": 5,
            "reason": "list_changed_while_paging",
        }
    ]


@pytest.mark.parametrize("change", ["stable", "deleted", "overlap", "added"])
def test_ranking_warns_when_the_last_page_no_longer_fits_the_first(change):
    goals, questions, claims = _fixture_rows(question_count=201, claim_count=0)
    questions[-1]["hypothesis"] = "Last row should rank first"
    original = _transport(goals, questions, claims)

    def handler(request):
        if (
            request.url.path == "/questions"
            and request.url.params.get("status") == "active"
            and int(request.url.params["offset"]) > 0
        ):
            page = {
                "stable": questions,
                "deleted": questions[1:],
                "overlap": [questions[0], *questions[:-1]],
                "added": [*questions, {**questions[0], "question_id": "new"}],
            }
            return _page(page[change], request)
        return original.handle_request(request)

    client = LabTrackerAPIClient(
        MCPSettings(base_url="http://testserver"), transport=httpx.MockTransport(handler)
    )
    try:
        result = client.next_questions(project_id=PROJECT_ID)
    finally:
        client.close()
    meta = result["meta"]
    if change == "stable":
        assert not meta["inputs_truncated"]
        assert result["data"][0]["question"]["question_id"] == "question-200"
    else:
        assert meta["inputs_truncated"]
        [warning] = meta["truncated_inputs"]
        assert warning["list"] == "questions"
        assert warning["reason"] == "list_changed_while_paging"
        assert meta["total_candidates"] == (202 if change == "added" else 200)


def test_next_questions_ranks_goal_linked_active_questions(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:

    def create(path, **fields):
        response = client.post(path, json=fields, headers=admin_auth_headers)
        assert response.status_code == 201, response.text
        return response.json()["data"]

    project = create("/projects", name="Ranked work")["project_id"]
    goal = create(f"/projects/{project}/goals", title="Paper", goal_type="paper")["goal_id"]
    unlinked, linked = [
        create(
            "/questions",
            project_id=project,
            text=text,
            question_type="descriptive",
            status="active",
        )["question_id"]
        for text in ("A first question?", "Which control supports the claim?")
    ]
    create(f"/goals/{goal}/links", entity_type="question", entity_id=linked, relation="addresses")

    payload = call_data_tool(client, admin_auth_headers, "lab_tracker_next_questions", limit=2)
    top, other = payload["data"]
    assert [top["question"]["question_id"], other["question"]["question_id"]] == [linked, unlinked]
    assert top["score"] > other["score"]
    action = payload["next_action"]
    assert action["tool"] == "lab_tracker_get_decision_context"
    context = call_data_tool(client, admin_auth_headers, action["tool"], **action["arguments"])[
        "data"
    ]

    assert context["scope"]["project"]["project_id"] == project
    assert [anchor["entity_id"] for anchor in context["scope"]["anchors"]] == [linked]
    assert context["questions"][0]["question_id"] == linked
