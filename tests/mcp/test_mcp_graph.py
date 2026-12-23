from __future__ import annotations

import asyncio

import pytest

from lab_tracker import mcp_server
from tests.support.mcp import PROJECT_ID, call_tool
from tests.support.project_graph import create_project_graph, create_question

pytestmark = pytest.mark.feature_reads


def test_fastmcp_graph_tool_schemas_publish_hard_bounds() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())
    tools_by_name = {tool.name: tool for tool in tools}

    search = tools_by_name["lab_tracker_search_graph"]
    neighborhood = tools_by_name["lab_tracker_get_graph_neighborhood"]
    assert search.inputSchema["properties"]["query"]["minLength"] == 2
    assert search.inputSchema["properties"]["query"]["maxLength"] == 256
    assert search.inputSchema["properties"]["limit"]["maximum"] == 100
    assert neighborhood.inputSchema["properties"]["depth"]["maximum"] == 2
    assert neighborhood.inputSchema["properties"]["max_nodes"]["maximum"] == 200
    assert neighborhood.inputSchema["properties"]["max_edges"]["maximum"] == 500
    assert "untrusted" in (neighborhood.description or "")


def test_search_follows_the_selected_project_and_returns_every_matching_record_once(
    client, admin_auth_headers, ask
):
    ids = create_project_graph(client, admin_auth_headers)
    project = ids["project_id"]
    create_question(client, admin_auth_headers, project, text="Evidence", status="staged")

    overview = ask("lab_tracker_graph_overview", project_id=project)
    assert overview["data"]["project"]["project_id"] == project
    assert overview["next_action"]["tool"] == "lab_tracker_search_graph"
    found = []
    for offset in (0, 1):
        search = ask(
            overview["next_action"]["tool"],
            project_id=project,
            query="evidence",
            entity_types=["question", "claim"],
            statuses=["active", "supported"],
            limit=1,
            offset=offset,
        )
        assert search["next_action"]["tool"] == "lab_tracker_get_graph_neighborhood"
        (item,) = search["data"]["items"]
        found.append(item["node"]["entity_id"])
        assert search["data"]["has_more"] is (offset == 0)
    assert set(found) == {ids["child_question_id"], ids["claim_id"]}


def test_inspect_only_incoming_support_and_request_full_claim_text_explicitly(
    client, admin_auth_headers, ask
):
    ids = create_project_graph(client, admin_auth_headers)
    anchor = dict(project_id=ids["project_id"], entity_type="claim", entity_id=ids["claim_id"])
    tool = "lab_tracker_get_graph_neighborhood"
    bounded = ask(tool, **anchor, depth=2, max_nodes=2, max_edges=1)["data"]
    assert bounded.get("anchor_content") is None
    assert bounded["truncation"]["truncated"]
    assert len(bounded["nodes"]) == len(bounded["edges"]) == 1

    response = ask(
        tool,
        **anchor,
        direction="incoming",
        relationships=["claim_analysis_support"],
        depth=2,
        include_anchor_content=True,
    )
    assert response["next_action"]["tool"] == "lab_tracker_get_decision_context"
    graph = response["data"]
    assert graph["requested_depth"] == 2
    assert graph["direction"] == "incoming"
    assert "Evidence supports the claim" in graph["anchor_content"]
    assert [node["entity_id"] for node in graph["nodes"]] == [ids["analysis_id"]]
    assert [edge["relationship"] for edge in graph["edges"]] == ["claim_analysis_support"]
    assert ask(tool, **anchor, direction="outgoing", node_types=["analysis"])["data"]["nodes"] == []
    datasets = ask(tool, **anchor, node_types=["dataset"])["data"]
    assert [node["entity_id"] for node in datasets["nodes"]] == [ids["dataset_id"]]


def test_missing_project_gives_a_structured_error(client, admin_auth_headers):
    tool = "lab_tracker_graph_overview"
    result = call_tool(client, admin_auth_headers, tool, project_id=PROJECT_ID)
    assert result["data"] is None
    assert result["error"]["operation"] == tool
    assert result["error"]["status_code"] == 404
