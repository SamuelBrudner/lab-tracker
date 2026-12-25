"""MCP reads suggest the Orient checkpoint for a project with no records (issue #293)."""

from __future__ import annotations

import httpx
import pytest

from lab_tracker.cli import _agents_fragment
from lab_tracker.decision_context_constants import (
    EMPTY_PROJECT_ORIENTATION_POLICY,
    MCP_SERVER_INSTRUCTIONS,
    managed_agent_activation_block,
)
from lab_tracker.mcp_tools.hints import ORIENTATION_CHECKPOINT_ACTION
from tests.support.mcp_project_reads import CONTEXT, OTHER_ID, OVERVIEW, PROJECT_ID
from tests.support.mcp_project_reads import call as call
from tests.support.mcp_project_reads import overview as _overview
from tests.support.mcp_project_reads import packet as _packet


@pytest.mark.parametrize("tool", [OVERVIEW, CONTEXT])
def test_orientation_stops_after_the_first_question(call, client, admin_auth_headers, tool):
    created = client.post("/projects", json={"name": "Underway"}, headers=admin_auth_headers)
    assert created.status_code == 201, created.text
    project_id = created.json()["data"]["project_id"]

    def read():
        return call(tool, project_id=project_id, server=(client, admin_auth_headers))

    hint = read()["next_action"]
    assert hint["action"] == ORIENTATION_CHECKPOINT_ACTION
    assert hint["tool"] is None
    assert f"/app/projects/{project_id}/onboarding" in hint["reason"]
    assert "Orient me to this project" in hint["reason"]
    assert "earlier history is not imported" in hint["reason"]
    assert "once per session" in hint["reason"]
    assert "underway" not in hint["reason"]

    question = client.post(
        "/questions",
        json={"project_id": project_id, "text": "Does it work?", "question_type": "descriptive"},
        headers=admin_auth_headers,
    )
    assert question.status_code == 201, question.text
    result = read()
    if tool == OVERVIEW:
        assert result["data"]["counts"]["question"]["total"] == 1
        assert result["next_action"]["tool"] == "lab_tracker_search_graph"
    else:
        assert result["data"]["scope"]["project"]["project_id"] == project_id
        assert result["next_action"]["tool"] == "lab_tracker_next_questions"


@pytest.mark.parametrize(
    "overview",
    [
        _overview(totals={"goal": 1}),
        _overview(totals={"note": 3}),
        _overview(last_capture_at="2026-10-01T00:00:00Z"),
        {"data": {"project": {"project_id": PROJECT_ID}}},
        {"data": {**_overview()["data"], "counts": {}}},
        _overview(totals={"note": False}),
    ],
    ids=["a-goal", "staged-notes", "captured-once", "older-server", "no-counts", "boolean"],
)
def test_uncertain_or_nonempty_overview_keeps_the_search_hint(call, overview):
    result = call(OVERVIEW, response=overview)
    assert result["data"] == overview["data"]
    assert result["next_action"]["tool"] == "lab_tracker_search_graph"


@pytest.mark.parametrize("tool", [OVERVIEW, CONTEXT])
@pytest.mark.parametrize("problem", ["missing-goals", "missing-coverage-id", "open-questions"])
def test_partial_or_contradictory_counts_never_suggest_a_fresh_start(call, tool, problem):
    overview = _overview()
    data = overview["data"]
    if problem == "missing-goals":
        del data["counts"]["goal"]
    elif problem == "missing-coverage-id":
        del data["coverage"]["project_id"]
    else:
        data["open_questions"] = [{"label": "An active question"}]
    result = call(tool, response=overview, packet=_packet())
    assert result["data"] == (data if tool == OVERVIEW else _packet()["data"])
    assert result["next_action"]["tool"] == (
        "lab_tracker_search_graph" if tool == OVERVIEW else "lab_tracker_next_questions"
    )


@pytest.mark.parametrize("problem", ["wrong-project", "wrong-coverage", "offline", 403, 503])
def test_unusable_confirmation_preserves_the_requested_context(call, problem):
    overview = _overview()
    if problem == "wrong-project":
        for key in ("project", "coverage"):
            overview["data"][key]["project_id"] = OTHER_ID
    elif problem == "wrong-coverage":
        overview["data"]["coverage"]["project_id"] = OTHER_ID
    elif problem == "offline":
        overview = httpx.ConnectError("connection refused")
    else:
        overview = problem
    result = call(CONTEXT, response=overview, packet=_packet())
    assert "error" not in result
    assert result["data"] == _packet()["data"]
    assert result["next_action"]["tool"] == "lab_tracker_next_questions"
    assert OTHER_ID not in str(result)


@pytest.mark.parametrize(
    "packet",
    [
        _packet(questions=[{"question_id": "q"}]),
        _packet(notes=[{"note_id": "n"}]),
        _packet(exploration_nodes=[{"node_id": "x"}]),
        {"data": {"scope": {"project": {"project_id": PROJECT_ID}}}},
    ],
)
def test_existing_or_incomplete_context_keeps_the_next_question(call, packet):
    result = call(CONTEXT, response=_overview(), packet=packet)
    assert result["data"] == packet["data"]
    assert result["next_action"]["tool"] == "lab_tracker_next_questions"


def test_a_filtered_context_with_saved_notes_is_not_an_empty_project(call):
    result = call(CONTEXT, packet=_packet(), response=_overview(totals={"note": 5}))
    assert result["next_action"]["tool"] == "lab_tracker_next_questions"


@pytest.mark.parametrize("tool", [OVERVIEW, CONTEXT])
@pytest.mark.parametrize("signal", ["status", "unreviewed", "pending"])
def test_existing_work_rules_out_an_empty_project_even_when_totals_are_zero(call, tool, signal):
    overview = _overview()
    data = overview["data"]
    if signal == "status":
        data["counts"]["question"]["by_status"] = {"active": 1}
    elif signal == "unreviewed":
        data["coverage"]["unreviewed_count"] = 1
    else:
        data["coverage"]["pending_change_sets"] = 1
    result = call(tool, response=overview, packet=_packet())
    assert result["data"] == (data if tool == OVERVIEW else _packet()["data"])
    assert result["next_action"]["tool"] == (
        "lab_tracker_search_graph" if tool == OVERVIEW else "lab_tracker_next_questions"
    )


@pytest.mark.parametrize("signal", ["coverage", "anchor"])
def test_a_late_empty_overview_does_not_erase_evidence_of_work_in_context(call, signal):
    packet = _packet()
    if signal == "coverage":
        packet["data"]["coverage"] = {
            "project_id": PROJECT_ID,
            "last_capture_at": "2026-12-01T00:00:00Z",
        }
    else:
        packet["data"]["scope"]["anchors"] = [{"entity_type": "dataset", "entity_id": "d"}]
    result = call(CONTEXT, packet=packet, response=_overview())
    assert result["data"] == packet["data"]
    assert result["next_action"]["tool"] == "lab_tracker_next_questions"


def test_a_next_action_the_server_already_set_wins(call):
    overview = _overview()
    overview["next_action"] = {"tool": None, "arguments": {}, "reason": "server says"}
    assert call(OVERVIEW, response=overview)["next_action"] == overview["next_action"]


def test_every_agent_instruction_surface_carries_the_orientation_policy() -> None:
    for text in (MCP_SERVER_INSTRUCTIONS, managed_agent_activation_block(), _agents_fragment()):
        assert EMPTY_PROJECT_ORIENTATION_POLICY in text
    assert ORIENTATION_CHECKPOINT_ACTION in EMPTY_PROJECT_ORIENTATION_POLICY
    assert "once per session" in EMPTY_PROJECT_ORIENTATION_POLICY
    assert "earlier history is not imported" in EMPTY_PROJECT_ORIENTATION_POLICY
    assert "a viewer needs edit access first" in EMPTY_PROJECT_ORIENTATION_POLICY
    assert "underway" not in EMPTY_PROJECT_ORIENTATION_POLICY
