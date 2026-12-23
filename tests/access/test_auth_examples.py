"""Run the documented MCP credentials and desktop profiles through the sign-in checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.support.paths import REPO_ROOT

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised by Python 3.10 CI
    import tomli as tomllib

from lab_tracker_client.auth import auth_doctor
from tests.support.guides import (
    AGENT_SETUP_DOC,
    DEVELOPMENT_REFERENCE_PATH,
    MCP_SKILLS_DOC,
    fenced_blocks,
    read,
)


@pytest.fixture(autouse=True)
def _clear_appdata(monkeypatch: pytest.MonkeyPatch) -> None:
    # `lt auth doctor` also scans `%APPDATA%\Claude`. Keep that candidate out of the
    # enumeration so the doc-example checks do not depend on the Claude Desktop
    # entries of the machine running them (tests/access/test_auth_cli.py does the same).
    monkeypatch.delenv("APPDATA", raising=False)


@pytest.mark.parametrize("doc", [MCP_SKILLS_DOC])
def test_mcp_environment_examples_use_an_lpat_not_username_password(doc: Path) -> None:
    blocks = [
        block for block in fenced_blocks(read(doc), "bash") if "LAB_TRACKER_BASE_URL=" in block
    ]
    assert blocks
    for block in blocks:
        assert "LAB_TRACKER_MCP_API_KEY=" in block, block
        assert "LAB_TRACKER_MCP_USERNAME" not in block, block
        assert "LAB_TRACKER_MCP_PASSWORD" not in block, block


def test_vscode_mcp_inputs_mark_username_password_as_deprecated() -> None:
    config = json.loads(read(REPO_ROOT / ".vscode" / "mcp.json"))
    inputs = {entry["id"]: entry["description"] for entry in config["inputs"]}
    for input_id in ("lt-username", "lt-password"):
        assert "deprecated" in inputs[input_id].lower(), inputs[input_id]
    assert "deprecated" not in inputs["lt-token"].lower(), inputs["lt-token"]


@pytest.mark.parametrize("doc", [MCP_SKILLS_DOC, AGENT_SETUP_DOC], ids=lambda path: path.name)
def test_documented_mcp_json_example_passes_lt_auth_doctor(tmp_path: Path, doc: Path) -> None:
    examples = [
        json.loads(block) for block in fenced_blocks(read(doc), "json") if '"mcpServers"' in block
    ]
    assert examples
    for index, example in enumerate(examples):
        repo = tmp_path / f"repo-{index}"
        repo.mkdir()
        (repo / ".mcp.json").write_text(json.dumps(example), encoding="utf-8")
        report = auth_doctor(repo, home=tmp_path / "empty-home")
        assert report["deprecated_count"] == 0, report
        assert report["warning_count"] == 0, report


def test_documented_codex_toml_example_passes_lt_auth_doctor(tmp_path: Path) -> None:
    examples = [
        block for block in fenced_blocks(read(AGENT_SETUP_DOC), "toml") if "mcp_servers" in block
    ]
    assert examples
    for index, example in enumerate(examples):
        parsed = tomllib.loads(example)
        entry = parsed["mcp_servers"]["lab-tracker"]
        assert entry["command"] != "lt-mcp", "a desktop entry uses the absolute path"
        assert "env" not in entry, "credentials stay in the saved profile"
        home = tmp_path / f"home-{index}"
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "config.toml").write_text(example, encoding="utf-8")
        report = auth_doctor(tmp_path / "repo", home=home)
        assert [reg["surface"] for reg in report["registrations"]] == ["codex"], report
        assert report["deprecated_count"] == 0, report
        assert report["warning_count"] == 0, report


@pytest.mark.parametrize("desktop_location", ["macos", "windows-appdata"])
def test_auth_doctor_reports_no_auth_for_the_documented_hand_registered_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop_location: str
) -> None:
    # `lt auth doctor` classifies auth only from an entry's own `env`, and never reads
    # the saved profile that supplies the token and URL. The documented entries carry
    # no `env`, so doctor reports `none` and no base URL for them; the Desktop
    # registration check in agent-setup.md must say so (see the test below).
    # The Desktop file goes where agent-setup.md says it lives on macOS or Windows;
    # `auth.py` enumerates both on every platform, so this does not depend on the OS.
    desktop = next(
        json.loads(block)
        for block in fenced_blocks(read(AGENT_SETUP_DOC), "json")
        if '"mcpServers"' in block
    )
    codex = next(
        block for block in fenced_blocks(read(AGENT_SETUP_DOC), "toml") if "mcp_servers" in block
    )
    home = tmp_path / "home"
    if desktop_location == "macos":
        desktop_dir = home / "Library" / "Application Support" / "Claude"
    else:
        appdata = tmp_path / "AppData" / "Roaming"
        monkeypatch.setenv("APPDATA", str(appdata))
        desktop_dir = appdata / "Claude"
    desktop_config = desktop_dir / "claude_desktop_config.json"
    codex_config = home / ".codex" / "config.toml"
    for path in (desktop_config, codex_config):
        path.parent.mkdir(parents=True)
    desktop_config.write_text(json.dumps(desktop), encoding="utf-8")
    codex_config.write_text(codex, encoding="utf-8")

    report = auth_doctor(tmp_path / "repo", home=home)

    observed = {
        reg["surface"]: (reg["auth_mode"], reg["base_url"]) for reg in report["registrations"]
    }
    assert observed == {"codex": ("none", None), "claude-desktop": ("none", None)}, report
    desktop_paths = [
        reg["path"] for reg in report["registrations"] if reg["surface"] == "claude-desktop"
    ]
    assert desktop_paths == [str(desktop_config)], report
    # The placeholder is not an absolute path, so doctor only adds its neutral note; the
    # missing-path warning is reserved for a real absolute path that does not exist.
    assert report["warning_count"] == 0, report


def test_documented_claude_desktop_example_with_a_real_path_passes_lt_auth_doctor(
    tmp_path: Path,
) -> None:
    # Once the reader replaces the placeholder with the path of an installed `lt-mcp`,
    # doctor finds the file and has nothing to say beyond the relaunch reminder.
    desktop = next(
        json.loads(block)
        for block in fenced_blocks(read(AGENT_SETUP_DOC), "json")
        if '"mcpServers"' in block
    )
    executable = tmp_path / "bin" / "lt-mcp"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    desktop["mcpServers"]["lab-tracker"]["command"] = str(executable)
    home = tmp_path / "home"
    desktop_config = home / "Library" / "Application Support" / "Claude"
    desktop_config.mkdir(parents=True)
    (desktop_config / "claude_desktop_config.json").write_text(
        json.dumps(desktop), encoding="utf-8"
    )

    report = auth_doctor(tmp_path / "repo", home=home)

    (registration,) = report["registrations"]
    assert registration["command"] == str(executable), report
    assert registration["command_is_absolute"] is True, report
    assert registration["command_exists"] is True, report
    assert report["warning_count"] == 0, report
    assert len(report["notes"]) == 1, report  # only the quit-and-reopen reminder


def test_claude_desktop_example_uses_an_absolute_command_and_no_credentials() -> None:
    blocks = [
        block for block in fenced_blocks(read(AGENT_SETUP_DOC), "json") if '"mcpServers"' in block
    ]
    assert blocks
    for block in blocks:
        entry = json.loads(block)["mcpServers"]["lab-tracker"]
        assert entry["command"] != "lt-mcp", "a desktop entry uses the absolute path"
        assert "env" not in entry, "credentials stay in the saved profile"
        assert "lpat_" not in block
        assert "LAB_TRACKER_MCP" not in block


def test_development_reference_uses_human_operated_profile_recovery() -> None:
    text = read(DEVELOPMENT_REFERENCE_PATH)
    assert "lt auth repair" in text
    assert "protected" in text and "profile" in text
    assert "hidden entry" in text
    assert "signed-in" in text
    assert "Tokens never pass through an agent or into desktop MCP settings" in text
    assert "verify the live host" in text
    blocks = fenced_blocks(text, "bash")
    assert not any("LAB_TRACKER_MCP_API_KEY=" in block for block in blocks)
