"""Common test data and controlled dependencies for mcp."""

from __future__ import annotations

from contextlib import closing

import httpx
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
