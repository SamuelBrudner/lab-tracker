from __future__ import annotations

import asyncio

import httpx
from fastapi.testclient import TestClient

from lab_tracker import mcp_server
from tests.support.mcp import (
    _json_response,
)
from tests.support.project_graph import create_project_graph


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


def test_draft_quality_read_tool_forwards_since_and_hint(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    calls: list[tuple[str, str | None]] = []

    class FakeClient:
        def draft_quality(self, project_id, *, since=None):
            calls.append((project_id, since))
            return {"data": {"project_id": project_id, "cells": [], "groups": []}}

        def close(self) -> None:
            return None

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: FakeClient())

    without_since = read_tools.lab_tracker_draft_quality("project-1")
    with_since = read_tools.lab_tracker_draft_quality(
        "project-1", since="2026-09-01T00:00:00+00:00"
    )

    assert without_since["next_action"]["tool"] == "lab_tracker_graph_overview"
    assert with_since["data"]["project_id"] == "project-1"
    assert calls == [("project-1", None), ("project-1", "2026-09-01T00:00:00+00:00")]
    assert "untrusted" in (read_tools.lab_tracker_draft_quality.__doc__ or "")


def test_graph_read_tools_forward_filters_and_next_actions(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    calls: list[tuple[str, object]] = []

    class FakeClient:
        def graph_overview(self, project_id):
            calls.append(("overview", project_id))
            return {"data": {"project": {"project_id": project_id}}}

        def search_graph(self, project_id, query, **kwargs):
            calls.append(("search", (project_id, query, kwargs)))
            return {"data": {"items": []}}

        def get_graph_neighborhood(self, project_id, entity_type, entity_id, **kwargs):
            calls.append(("neighborhood", (project_id, entity_type, entity_id, kwargs)))
            return {"data": {"nodes": [], "edges": []}}

        def close(self) -> None:
            return None

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: FakeClient())

    overview = read_tools.lab_tracker_graph_overview("project-1")
    search = read_tools.lab_tracker_search_graph(
        "project-1",
        "control",
        entity_types=["question", "claim"],
        statuses=["active"],
        limit=7,
        offset=3,
    )
    neighborhood = read_tools.lab_tracker_get_graph_neighborhood(
        "project-1",
        "claim",
        "claim-1",
        direction="incoming",
        relationships=["claim_analysis_support"],
        node_types=["analysis"],
        depth=2,
        max_nodes=20,
        max_edges=30,
        include_anchor_content=True,
    )

    assert overview["next_action"]["tool"] == "lab_tracker_search_graph"
    assert search["next_action"]["tool"] == "lab_tracker_get_graph_neighborhood"
    assert neighborhood["next_action"]["tool"] == "lab_tracker_get_decision_context"
    assert calls == [
        ("overview", "project-1"),
        (
            "search",
            (
                "project-1",
                "control",
                {
                    "entity_types": ["question", "claim"],
                    "statuses": ["active"],
                    "limit": 7,
                    "offset": 3,
                },
            ),
        ),
        (
            "neighborhood",
            (
                "project-1",
                "claim",
                "claim-1",
                {
                    "direction": "incoming",
                    "relationships": ["claim_analysis_support"],
                    "node_types": ["analysis"],
                    "depth": 2,
                    "max_nodes": 20,
                    "max_edges": 30,
                    "include_anchor_content": True,
                },
            ),
        ),
    ]


def test_graph_api_client_forwards_repeated_filters_and_bounds(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    ids = create_project_graph(client, admin_auth_headers)
    project = ids["project_id"]
    excluded = client.post(
        "/questions",
        json={
            "project_id": project,
            "text": "Evidence",
            "question_type": "descriptive",
            "status": "staged",
        },
        headers=admin_auth_headers,
    )
    assert excluded.status_code == 201, excluded.text

    def bridge(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        response = client.request(
            request.method, request.url.raw_path.decode("ascii"), headers=admin_auth_headers
        )
        return _json_response(response.status_code, response.json())

    api = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(bridge),
    )
    try:
        assert api.graph_overview(project)["data"]["project"]["project_id"] == project
        found = []
        for offset in (0, 1):
            page = api.search_graph(
                project,
                "evidence",
                entity_types=["question", "claim"],
                statuses=["active", "supported"],
                limit=1,
                offset=offset,
            )["data"]
            (item,) = page["items"]
            found.append(item["node"]["entity_id"])
            assert page["has_more"] is (offset == 0)
        assert set(found) == {ids["child_question_id"], ids["claim_id"]}

        graph = api.get_graph_neighborhood(
            project,
            "claim",
            ids["claim_id"],
            direction="incoming",
            relationships=["claim_analysis_support"],
            node_types=["analysis"],
            depth=2,
            max_nodes=2,
            max_edges=1,
            include_anchor_content=True,
        )["data"]
        assert graph["requested_depth"] == 2
        assert graph["direction"] == "incoming"
        assert "Evidence supports the claim" in graph["anchor_content"]
        assert [node["entity_id"] for node in graph["nodes"]] == [ids["analysis_id"]]
        assert [edge["relationship"] for edge in graph["edges"]] == ["claim_analysis_support"]
        bounded = api.get_graph_neighborhood(
            project, "claim", ids["claim_id"], depth=2, max_nodes=2, max_edges=1
        )["data"]
        assert bounded["truncation"]["truncated"]
        assert len(bounded["nodes"]) == len(bounded["edges"]) == 1
    finally:
        api.close()


def test_graph_read_tools_fail_soft_on_api_errors(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    class FailingClient:
        def graph_overview(self, _project_id):
            raise mcp_server.LabTrackerAPIValidationError(
                "Invalid graph request.",
                status_code=422,
                code="validation_error",
            )

        def close(self) -> None:
            return None

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: FailingClient())

    payload = read_tools.lab_tracker_graph_overview("project-1")

    assert payload["error"]["operation"] == "lab_tracker_graph_overview"
    assert payload["error"]["status_code"] == 422
