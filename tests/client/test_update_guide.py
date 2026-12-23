"""Compare the update instructions with the files and options the CLI offers."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from lab_tracker.cli import main as lab_tracker_main
from lab_tracker.cli import update_consumer_repo
from lab_tracker.setup_guide import setup_guide_markdown
from lab_tracker_client import cli as lt_cli
from lab_tracker_client.registry import registry_path
from tests.support.guides import (
    AGENT_SETUP_DOC,
    CAPTURE_REFERENCE_PATH,
    DOCS,
    MCP_SKILLS_DOC,
    SKILL_PATH,
    maintained_docs,
    read,
)
from tests.support.paths import REPO_ROOT


def _scaffold_files_rewritten_by_update(root: Path) -> list[str]:
    update_consumer_repo(root)
    for path in root.rglob("*"):
        if path.is_file():
            path.write_text("stale\n", encoding="utf-8")
    result = update_consumer_repo(root, dry_run=True)
    return sorted(path.relative_to(root).as_posix() for path in result.backups)


def test_setup_doc_lists_every_rewritten_scaffold_file(tmp_path: Path) -> None:
    doc = DOCS / "setup.md"
    rewritten = _scaffold_files_rewritten_by_update(tmp_path)
    assert ".gemini/settings.json" in rewritten
    section_start = "### Update a consumer repo after upgrading"
    section = read(doc).split(section_start, 1)[1].lstrip("\n").split("\n\n", 1)[0]
    missing = [name for name in rewritten if f"`{name}`" not in section]
    assert not missing, f"{doc.name} omits files `lt update` rewrites: {missing}"


def test_capture_reference_routes_setup_to_the_setup_skill() -> None:
    assert "`lab-tracker-setup`" in read(CAPTURE_REFERENCE_PATH)
    assert (SKILL_PATH.parent.parent / "lab-tracker-setup" / "SKILL.md").is_file()


# `lt update` flags named in prose must exist, and the machine-wide skills
# refresh must stay documented next to the repo-scoped update.
_LT_UPDATE_INVOCATION = re.compile(r"\b(?:lt|lab-tracker) update\b([^\n`]*)")
_LONG_FLAG = re.compile(r"--[a-z][a-z-]*")


def _lt_update_option_strings() -> set[str]:
    parser = lt_cli._build_parser()
    subparsers = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    return set(subparsers.choices["update"]._option_string_actions)


def test_documented_lt_update_flags_exist() -> None:
    accepted = _lt_update_option_strings()
    assert "--skills-only" in accepted
    unknown = [
        f"{path.relative_to(REPO_ROOT)}: {match.group(0).strip()}"
        for path in (*maintained_docs(), SKILL_PATH, *SKILL_PATH.parent.glob("references/*.md"))
        for match in _LT_UPDATE_INVOCATION.finditer(read(path))
        if set(_LONG_FLAG.findall(match.group(1))) - accepted
    ]
    assert not unknown, f"documented `lt update` flags that the parser rejects: {unknown}"


@pytest.mark.parametrize(
    "text",
    [read(DOCS / "setup.md"), setup_guide_markdown()],
    ids=["setup.md", "setup-guide"],
)
def test_lt_update_docs_describe_the_skills_only_refresh(text: str) -> None:
    text = " ".join(text.split())
    assert "`lt update --skills-only`" in text
    assert "machine-wide" in text


# `--skills-only` writes only under the skill homes, and a relative
# LAB_TRACKER_SKILLS_HOME resolves against the current directory (pinned by
# tests/client/test_lab_tracker_init.py), so every "never touches the current directory"
# claim carries that qualifier.
_RELATIVE_SKILLS_HOME_QUALIFIER = (
    "a relative `LAB_TRACKER_SKILLS_HOME` resolves against the current directory"
)


@pytest.mark.parametrize(
    "text",
    [
        read(DOCS / "setup.md"),
        read(AGENT_SETUP_DOC),
        read(MCP_SKILLS_DOC),
        setup_guide_markdown(),
    ],
    ids=["setup.md", "agent-setup.md", "mcp-skills.md", "setup-guide"],
)
def test_skills_only_docs_qualify_the_current_directory_claim(text: str) -> None:
    assert _RELATIVE_SKILLS_HOME_QUALIFIER in " ".join(text.split())


@pytest.mark.parametrize("main", [lt_cli.main, lab_tracker_main], ids=["lt", "lab-tracker"])
def test_skills_only_help_qualifies_the_current_directory_claim(
    main, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["update", "--help"])

    assert excinfo.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "LAB_TRACKER_SKILLS_HOME is a relative path (use an absolute one)" in help_text


def test_setup_doc_defines_the_applied_repos_registry() -> None:
    text = " ".join(read(DOCS / "setup.md").split())
    assert f"`~/.lab-tracker/{registry_path().name}`" in text
    assert "`lt doctor --all` sweeps it" in text


def test_setup_guide_does_not_say_a_bare_lt_update_refreshes_the_skill() -> None:
    guide = " ".join(setup_guide_markdown().split())
    assert "`lt update` refreshes them" not in guide
    assert "refreshes everything after upgrades" not in guide
    assert "`lt update` refreshes the repo's files only" in guide
    assert "`lt update --install-skills` refreshes the skill" in guide


def test_setup_doc_says_only_install_skills_refreshes_the_skill_with_the_repo() -> None:
    text = " ".join(read(DOCS / "setup.md").split())
    assert "Bare `lt update` refreshes the repo's files only" in text
    assert any(
        f"`lt update --install-skills` refreshes {skills} in addition to the repo" in text
        for skills in ("the skill", "both skills")
    )
