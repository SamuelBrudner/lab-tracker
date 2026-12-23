"""Common test data and controlled dependencies for mcp."""

from __future__ import annotations

import asyncio
from contextlib import closing
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings

# Path-bound ids must be canonical UUIDs; the client refuses anything else (H7).
PROJECT_ID = "11111111-1111-4111-8111-111111111111"
GOAL_ID = "55555555-5555-4555-8555-555555555555"
VIZ_ID = "77777777-7777-4777-8777-777777777777"


def _json_response(status_code: int, payload: dict) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


def mcp_client(client: TestClient, headers: dict[str, str]) -> LabTrackerAPIClient:
    """Build a new client for a tool that closes its connection on return."""
    settings = MCPSettings(
        base_url="http://testserver", api_key=headers["Authorization"].split()[1]
    )
    return LabTrackerAPIClient(settings, transport=client._transport)


def in_process_mcp(client: TestClient, headers: dict[str, str]):
    """Use the MCP client against the test app with the caller's credentials."""
    return closing(mcp_client(client, headers))


def call_tool(
    client: TestClient, headers: dict[str, str], name: str, **arguments: Any
) -> dict[str, Any]:
    """Call the registered MCP tool, with HTTP routed into the test application."""
    from lab_tracker.mcp_server import server
    from lab_tracker.mcp_tools import read, write

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(read, "client_from_env", lambda: mcp_client(client, headers))
        patch.setattr(write, "client_from_env", lambda: mcp_client(client, headers))
        try:
            _, structured = asyncio.run(server.call_tool(name, arguments))
        finally:
            read.close_cached_read_client()
    return structured.get("result", structured)


def call_data_tool(
    client: TestClient, headers: dict[str, str], name: str, **arguments: Any
) -> dict[str, Any]:
    """Require a record or list response, preserving its metadata and next action."""
    result = call_tool(client, headers, name, **arguments)
    assert result.get("data") is not None, result
    return result
