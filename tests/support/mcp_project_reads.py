"""Use registered project tools with the test API or a controlled HTTP reply."""

import asyncio
from typing import Any

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings
from lab_tracker.mcp_tools import read as read_tools
from tests.support.mcp import mcp_client

PROJECT_ID = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
_TYPES = (
    "question",
    "session",
    "note",
    "dataset",
    "analysis",
    "claim",
    "exploration_node",
    "visualization",
    "goal",
)
_PACKET_LISTS = (
    "questions",
    "notes",
    "sessions",
    "datasets",
    "analyses",
    "claims",
    "visualizations",
    "exploration_nodes",
)


def overview(*, totals: dict[str, int] | None = None, last_capture_at: str | None = None) -> Any:
    counts = {name: {"total": (totals or {}).get(name, 0), "by_status": {}} for name in _TYPES}
    return {
        "data": {
            "project": {"project_id": PROJECT_ID, "name": "P"},
            "counts": counts,
            "coverage": {"project_id": PROJECT_ID, "last_capture_at": last_capture_at},
        }
    }


def packet(**lists: list[object]) -> Any:
    data: dict[str, Any] = {name: lists.get(name, []) for name in _PACKET_LISTS}
    data["scope"] = {"project": {"project_id": PROJECT_ID}, "anchors": []}
    return {"data": data}


OTHER_ID = "2609a0e9-3b99-4719-b6a0-694cc96efa13"
OVERVIEW = "lab_tracker_graph_overview"
CONTEXT = "lab_tracker_get_decision_context"


@pytest.fixture
def call(monkeypatch):
    """Use the registered tools with either the test app or a simulated older API."""

    def invoke(tool, *, project_id=PROJECT_ID, server=None, response=None, packet=None, **options):
        def respond(request):
            if request.url.path == "/assistant/decision-context":
                return httpx.Response(200, json=packet)
            if callable(response):
                return response(request)
            if isinstance(response, Exception):
                raise response
            if isinstance(response, int):
                return httpx.Response(response, json={"error": {"message": "unavailable"}})
            return httpx.Response(200, json=response)

        def connect():
            if server:
                return mcp_client(*server)
            return LabTrackerAPIClient(
                MCPSettings(base_url="http://testserver"),
                transport=httpx.MockTransport(respond),
            )

        monkeypatch.setattr(read_tools, "client_from_env", connect)
        arguments = dict(options)
        if project_id is not None:
            arguments["project_id"] = project_id
        if tool == CONTEXT:
            arguments.update(task_kind="summary", query="where does the work stand")
        try:
            _, result = asyncio.run(mcp_server.server.call_tool(tool, arguments))
            return result.get("result", result)
        finally:
            read_tools.close_cached_read_client()

    return invoke
