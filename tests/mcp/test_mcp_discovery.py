from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from lab_tracker import mcp_server
from lab_tracker.artifact_resolution_limits import (
    MAX_ARTIFACT_BYTE_OFFSET,
    MAX_INLINE_ARTIFACT_BYTES,
)
from lab_tracker.cli import _cursor_mcp_json, _mcp_json
from lab_tracker.decision_context_constants import code_facing_idioms
from lab_tracker.mcp_tools import READ_TOOLS, WRITE_TOOLS


def test_fastmcp_registers_lab_tracker_tools() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())

    names = {tool.name for tool in tools}
    tools_by_name = {tool.name: tool for tool in tools}
    assert "lab_tracker_health" in names
    assert "lab_tracker_readiness" in names
    assert "lab_tracker_describe_schema" in names
    assert "lab_tracker_search" in names
    assert "lab_tracker_graph_overview" in names
    assert "lab_tracker_search_graph" in names
    assert "lab_tracker_get_graph_neighborhood" in names
    assert "lab_tracker_get_decision_context" in names
    assert "CALL THIS FIRST" in (
        tools_by_name["lab_tracker_get_decision_context"].description or ""
    )
    assert "lab_tracker_next_questions" in names
    assert "lab_tracker_list_datasets" in names
    assert "lab_tracker_list_analyses" in names
    assert "lab_tracker_list_claims" in names
    assert "lab_tracker_list_visualizations" in names
    assert "lab_tracker_list_goals" in names
    assert "lab_tracker_get_goal" in names
    assert "lab_tracker_list_node_goals" in names
    assert "lab_tracker_publication_readiness" in names
    assert "lab_tracker_draft_quality" in names
    assert "lab_tracker_get_claim_provenance" in names
    assert "lab_tracker_export_goal_artifact" in names
    assert "lab_tracker_export_question_subtree" in names
    assert "lab_tracker_create_note" in names
    assert "lab_tracker_create_dataset" in names
    assert "lab_tracker_create_analysis" in names
    assert "lab_tracker_create_claim" in names
    assert "lab_tracker_create_visualization" in names
    assert "lab_tracker_create_goal" in names
    assert "lab_tracker_update_goal" in names
    assert "lab_tracker_link_node_to_goal" in names
    assert "lab_tracker_upload_visualization_file" in names
    assert "lab_tracker_record_evidence_bundle" in names
    assert "lab_tracker_list_question_refactors" in names
    assert "lab_tracker_request_graph_draft" in names
    assert "lab_tracker_list_my_drafts" in names
    assert "created staged" in (tools_by_name["lab_tracker_create_note"].description or "")
    assert "never accept or commit" in (
        tools_by_name["lab_tracker_list_my_drafts"].description or ""
    )
    assert mcp_server.server.instructions is not None
    assert "CALL THIS FIRST before research-facing decisions" in (mcp_server.server.instructions)
    assert "what to plot" in mcp_server.server.instructions
    assert "AI can suggest; only a person commits" in mcp_server.server.instructions
    assert "lab_tracker_graph_overview" in mcp_server.server.instructions


def test_fastmcp_artifact_tool_schema_publishes_portable_content_bounds() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())
    tool = {item.name: item for item in tools}["lab_tracker_resolve_artifact"]

    max_bytes_schema = tool.inputSchema["properties"]["max_bytes"]["anyOf"][0]
    byte_start_schema = tool.inputSchema["properties"]["byte_start"]["anyOf"][0]
    byte_end_schema = tool.inputSchema["properties"]["byte_end"]["anyOf"][0]
    assert max_bytes_schema == {
        "type": "integer",
        "maximum": MAX_INLINE_ARTIFACT_BYTES,
        "minimum": 1,
    }
    assert byte_start_schema == {
        "type": "integer",
        "maximum": MAX_ARTIFACT_BYTE_OFFSET,
        "minimum": 0,
    }
    assert byte_end_schema == byte_start_schema


@pytest.mark.parametrize(
    "invalid_max_bytes",
    [True, 1.0, "1", 0, MAX_INLINE_ARTIFACT_BYTES + 1],
)
def test_fastmcp_artifact_call_rejects_coercion_before_client_acquisition(
    monkeypatch,
    invalid_max_bytes,
) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    acquisitions = 0

    def unexpected_client():
        nonlocal acquisitions
        acquisitions += 1
        raise AssertionError("invalid FastMCP input acquired an API client")

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", unexpected_client)

    with pytest.raises(ToolError, match="validation error"):
        asyncio.run(
            mcp_server.server.call_tool(
                "lab_tracker_resolve_artifact",
                {
                    "entity_type": "dataset",
                    "entity_id": "dataset-1",
                    "max_bytes": invalid_max_bytes,
                },
            )
        )

    assert acquisitions == 0


def test_fastmcp_tool_annotations_mark_reads_and_writes_for_copilot() -> None:
    tools = asyncio.run(mcp_server.server.list_tools())
    tools_by_name = {tool.name: tool for tool in tools}

    health = tools_by_name["lab_tracker_health"]
    assert health.annotations is not None
    assert health.annotations.title == "Lab Tracker Health"
    assert health.annotations.readOnlyHint is True
    assert health.annotations.openWorldHint is True

    refactor_history = tools_by_name["lab_tracker_list_question_refactors"]
    assert refactor_history.annotations is not None
    assert refactor_history.annotations.readOnlyHint is True
    assert "lab_tracker_list_question_refactors" in {tool.__name__ for tool in READ_TOOLS}
    assert "lab_tracker_list_question_refactors" not in {tool.__name__ for tool in WRITE_TOOLS}
    commit_draft = tools_by_name["lab_tracker_commit_graph_draft"]
    assert commit_draft.annotations is not None
    assert commit_draft.annotations.readOnlyHint is False
    assert commit_draft.annotations.destructiveHint is True
    accept_draft = tools_by_name["lab_tracker_accept_graph_draft_operations"]
    assert accept_draft.annotations is not None
    assert accept_draft.annotations.destructiveHint is False
    get_draft = tools_by_name["lab_tracker_get_graph_draft"]
    assert get_draft.annotations is not None
    assert get_draft.annotations.readOnlyHint is True

    for graph_tool_name in (
        "lab_tracker_graph_overview",
        "lab_tracker_search_graph",
        "lab_tracker_get_graph_neighborhood",
    ):
        graph_tool = tools_by_name[graph_tool_name]
        assert graph_tool.annotations is not None
        assert graph_tool.annotations.readOnlyHint is True
        assert graph_tool_name in {tool.__name__ for tool in READ_TOOLS}
        assert graph_tool_name not in {tool.__name__ for tool in WRITE_TOOLS}

    create_note = tools_by_name["lab_tracker_create_note"]
    assert create_note.annotations is not None
    assert create_note.annotations.readOnlyHint is False
    assert create_note.annotations.destructiveHint is False

    refactor = tools_by_name["lab_tracker_refactor_question"]
    update_goal = tools_by_name["lab_tracker_update_goal"]
    assert refactor.annotations is not None
    assert refactor.annotations.destructiveHint is True
    assert update_goal.annotations is not None
    assert update_goal.annotations.destructiveHint is True

    evidence_bundle = tools_by_name["lab_tracker_record_evidence_bundle"]
    description = evidence_bundle.description or ""
    assert description.startswith("Preview or atomically record an evidence bundle")
    assert "defaults to dry-run" in description
    assert "idempotency_key is required" in description


def test_fastmcp_registers_agent_consultation_policy_resource() -> None:
    resources = asyncio.run(mcp_server.server.list_resources())

    uris = {str(resource.uri) for resource in resources}
    assert "lab-tracker://agent-consultation-policy" in uris
    assert "lab-tracker://code-conventions" in uris


def test_code_conventions_resource_matches_package_generator() -> None:
    assert mcp_server.lab_tracker_code_conventions() == code_facing_idioms()
    assert "lab-tracker://code-conventions" in mcp_server.server.instructions
    instructions = (mcp_server.server.instructions or "").lower()
    for forbidden in ("pip install", "execute", "curl "):
        assert forbidden not in instructions


def test_copilot_mcp_config_uses_servers_schema() -> None:
    config = json.loads(Path(".vscode/mcp.json").read_text(encoding="utf-8"))
    server = config["servers"]["lab-tracker"]
    env = server["env"]

    assert "mcpServers" not in config
    assert server["type"] == "stdio"
    assert server["command"] == "lt-mcp"
    assert env["LAB_TRACKER_BASE_URL"] == "http://127.0.0.1:8000"
    assert env["LAB_TRACKER_MCP_API_KEY"] == "${input:lt-token}"
    assert env["LAB_TRACKER_MCP_USERNAME"] == "${input:lt-username}"
    assert env["LAB_TRACKER_MCP_PASSWORD"] == "${input:lt-password}"


def test_committed_mcp_json_matches_init_template() -> None:
    assert json.loads(Path(".mcp.json").read_text(encoding="utf-8")) == json.loads(_mcp_json())


def test_committed_cursor_mcp_json_uses_mcpservers_and_matches_template() -> None:
    config = json.loads(Path(".cursor/mcp.json").read_text(encoding="utf-8"))

    # Cursor uses the top-level mcpServers shape, not Copilot's `servers` schema.
    assert "servers" not in config
    assert config["mcpServers"]["lab-tracker"]["command"] == "lt-mcp"
    assert config == json.loads(_cursor_mcp_json())


def test_mcp_entrypoint_initializes_over_stdio(tmp_path: Path) -> None:
    async def check_server() -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "lab_tracker.mcp_server"],
            env={
                "LAB_TRACKER_BASE_URL": "http://127.0.0.1:8000",
                "LAB_TRACKER_CONFIG_DIR": str(tmp_path),
                "LAB_TRACKER_MCP_TRANSPORT": "stdio",
            },
        )
        with anyio.fail_after(20):
            async with (
                stdio_client(parameters) as (read, write),
                ClientSession(read, write) as session,
            ):
                initialized = await session.initialize()
                assert initialized.serverInfo.name == mcp_server.SERVER_NAME
                tools = await session.list_tools()
                assert "lab_tracker_health" in {tool.name for tool in tools.tools}

    asyncio.run(check_server())
