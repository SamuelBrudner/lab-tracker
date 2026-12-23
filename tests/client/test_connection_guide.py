"""Connection checks, diagnostics and command help in the setup guides."""

from __future__ import annotations

import argparse
import ast
import inspect
import re
from pathlib import Path

import pytest

from lab_tracker import mcp_server
from lab_tracker_client import cli as lt_cli
from lab_tracker_client import connection_diagnostics
from lab_tracker_client import setup as setup_helpers
from lab_tracker_client.transport import HEALTH_PROBE_DEADLINE_SECONDS
from tests.support.guides import (
    AGENT_SETUP_DOC,
    DOCS,
    read,
)

# The lt-mcp smoke check and the /health probes are bounded, and the prose that
# says so names the bounds the code enforces. Both advisory /health probes share
# the per-phase timeout and the response deadline.
_RELEASE_AWARENESS_DOCS = [DOCS / "setup.md", DOCS / "retained-v1-surface.md"]


@pytest.mark.parametrize("doc", _RELEASE_AWARENESS_DOCS, ids=lambda path: path.name)
def test_docs_state_the_lt_mcp_smoke_check_limit(doc: Path) -> None:
    text = " ".join(read(doc).split())
    assert f"{setup_helpers._MCP_IMPORT_TIMEOUT_SECONDS:g}-second limit" in text


@pytest.mark.parametrize("doc", _RELEASE_AWARENESS_DOCS, ids=lambda path: path.name)
def test_docs_state_the_health_probe_bounds(doc: Path) -> None:
    text = " ".join(read(doc).split())
    timeout = setup_helpers._HEALTH_PROBE_TIMEOUT_SECONDS
    assert timeout == mcp_server._RELEASE_PROBE_TIMEOUT_SECONDS
    assert f"{timeout:g}-second connect and read timeouts" in text
    # The deadline covers the wait for the headers, not only the body.
    deadline = f"{HEALTH_PROBE_DEADLINE_SECONDS:g}-second deadline on the whole response"
    assert deadline in text
    assert "headers included" in text
    # Neither the deadline nor the connect timeout bounds name resolution, and the
    # connect timeout applies to each resolved address (verified with a stalled
    # getaddrinfo and a host with several unreachable addresses), so the docs
    # must not present the connect timeout as the whole bound on connecting.
    assert "Getting connected is outside that deadline" in text
    assert "each address a name resolves to" in text


def test_agent_setup_doc_states_the_same_health_probe_bounds_as_the_code() -> None:
    # `lt setup status` and `lt setup connect` share the probe; the guide once
    # called its bound "the existing two-second HTTP timeout" and named no deadline.
    text = " ".join(read(AGENT_SETUP_DOC).split())
    timeout = setup_helpers._HEALTH_PROBE_TIMEOUT_SECONDS
    assert f"{timeout:g}-second connect and read timeouts" in text
    assert f"{HEALTH_PROBE_DEADLINE_SECONDS:g}-second deadline on the whole response" in text
    assert "two-second HTTP timeout" not in text


def test_setup_doc_describes_the_lt_mcp_startup_safety_probe_as_the_code_behaves() -> None:
    # The behaviour itself is pinned by tests/mcp/test_mcp_server.py and
    # tests/mcp/test_mcp_hosted_surface.py (loopback skip, hosted fail-closed, stdio
    # fail-soft, an unbuildable client); this pins that the prose says the same.
    text = " ".join(read(DOCS / "setup.md").split())
    assert "just before it refuses to start" not in text
    assert "separate startup safety probe (`GET /readiness`) before that check" in text
    assert "Over stdio it probes only a remote API target, not a loopback one" in text
    assert "refuses to start only when the probe confirms that the API has authentication" in text
    assert "still starts when the HTTP client cannot be built" in text
    assert "each probe that needs the client writes its own stderr line" in text
    assert "after one stderr notice" not in text
    assert "A hosted (streamable-http) `lt-mcp` is stricter: it always probes" in text
    assert "refuses to start when it cannot confirm that the API has authentication enabled" in text


def test_retained_surface_names_the_lt_hpc_command_not_its_adapter_id() -> None:
    # `lt hpc` is the command; `lt-hpc` is only the adapter id its notes carry.
    assert "`lt-hpc`" not in read(DOCS / "retained-v1-surface.md")


def _emitted_diagnosis_codes() -> set[str]:
    """Every literal ``diagnosis`` value the connection probe can report."""

    codes: set[str] = set()
    for module in (connection_diagnostics, setup_helpers):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            value: ast.expr | None = None
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "diagnosis" for t in node.targets)
            ) or (isinstance(node, ast.keyword) and node.arg == "diagnosis"):
                value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                codes.add(value.value)
    return codes


def test_agent_setup_diagnosis_table_lists_every_diagnosis_the_probe_reports() -> None:
    codes = _emitted_diagnosis_codes()
    assert {"tls_handshake_failed", "proxy_connection_failed", "http_error"} <= codes
    text = read(AGENT_SETUP_DOC)
    missing = sorted(code for code in codes if f"| `{code}` |" not in text)
    assert not missing, f"diagnosis codes missing from the agent-setup table: {missing}"


def test_lt_doctor_help_names_every_check_it_runs() -> None:
    help_text = " ".join(lt_cli._build_parser().format_help().split())
    assert "code-facing idiom blocks, that lt-mcp can start" in help_text
    assert "whether this client is behind its server" in help_text
    assert "an unreachable server is a warning, not a failure" in help_text


_LONG_FLAG = re.compile(r"--[a-z][a-z-]*")


def test_documented_verify_mcp_flags_exist() -> None:
    parser = lt_cli._build_parser()
    top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    setup = top.choices["setup"]
    setup_verbs = next(a for a in setup._actions if isinstance(a, argparse._SubParsersAction))
    accepted = set(setup_verbs.choices["verify-mcp"]._option_string_actions)
    assert {"--command", "--expected-revision"} <= accepted
    invocation = re.compile(r"\blt setup verify-mcp\b([^\n`]*)")
    text = read(AGENT_SETUP_DOC)
    flags = {flag for match in invocation.finditer(text) for flag in _LONG_FLAG.findall(match[1])}
    assert "--command" in flags
    assert not flags - accepted, sorted(flags - accepted)


def test_verify_mcp_command_help_matches_the_documented_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # agent-setup.md says verify-mcp prefers the lt-mcp next to the lt you ran;
    # `_resolve_mcp_executable` does so, and the flag's own help must agree.
    with pytest.raises(SystemExit) as exit_info:
        lt_cli.main(["setup", "verify-mcp", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Defaults to the lt-mcp installed beside this lt, else lt-mcp on PATH" in help_text
    assert "Defaults to lt-mcp on PATH" not in help_text
    assert "prefers the `lt-mcp` next to the `lt` you ran" in " ".join(
        read(AGENT_SETUP_DOC).split()
    )
