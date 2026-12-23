"""Cross-guide policies, inventories and links shared by multiple features."""

from __future__ import annotations

import re

from lab_tracker.decision_context_constants import (
    EMPTY_PROJECT_ORIENTATION_POLICY,
)
from lab_tracker.mcp_tools import READ_TOOLS, WRITE_TOOLS
from lab_tracker.mcp_tools.hints import orientation_checkpoint_hint
from lab_tracker.setup_guide import setup_guide_markdown
from tests.support.guides import (
    AGENT_SETUP_DOC,
    DOCS,
    SKILL_PATH,
    collapsed_whitespace,
    maintained_docs,
    read,
)
from tests.support.paths import REPO_ROOT
from tests.support.read_opacity_inventory import READ_OPACITY_VARIANTS_BY_SUITE


def test_docs_do_not_embed_operator_home_directories() -> None:
    home_path = re.compile(r"/(?:Users|home)/[A-Za-z][\w.-]*/")
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}: {line.strip()}"
        for path in maintained_docs()
        for number, line in enumerate(read(path).splitlines(), start=1)
        if home_path.search(line)
    ]
    assert not offenders, offenders


_OPACITY_ROW = re.compile(r"(?m)^\| (?P<slice>[^|*]+?) \| (?P<variants>\d+) \| (?P<ops>\d+) \|")
_OPACITY_TOTAL = re.compile(r"(?m)^\| \*\*Total\*\* \| \*\*(\d+)\*\* \| \*\*(\d+)\*\* \|")
_OPACITY_SLICES = {
    "Core": "core",
    "Evidence and artifacts": "evidence_artifact",
    "Workflow and registry": "workflow_registry",
    "Acquisition": "acquisition",
}


def test_read_opacity_inventory_doc_counts_match_the_inventory() -> None:
    text = read(DOCS / "read-opacity-inventory.md")
    documented = {
        _OPACITY_SLICES[match["slice"]]: (int(match["variants"]), int(match["ops"]))
        for match in _OPACITY_ROW.finditer(text)
    }
    actual = {
        suite: (len(variants), len({variant.operation_id for variant in variants}))
        for suite, variants in READ_OPACITY_VARIANTS_BY_SUITE.items()
    }
    assert documented == actual

    total = _OPACITY_TOTAL.search(text)
    assert total is not None
    all_variants = [v for variants in READ_OPACITY_VARIANTS_BY_SUITE.values() for v in variants]
    assert (int(total[1]), int(total[2])) == (
        len(all_variants),
        len({variant.operation_id for variant in all_variants}),
    )
    for suite in READ_OPACITY_VARIANTS_BY_SUITE:
        suite_test = f"../tests/access/test_{suite}_read_opacity.py"
        assert suite_test in text, f"no executable-contract link for {suite}"
        assert (DOCS / suite_test).resolve().is_file()


def test_docs_state_mcp_tool_counts_that_match_the_registered_tuples() -> None:
    pattern = re.compile(r"(\d+) tools\** \((\d+) read / (\d+) write")
    expected = (len(READ_TOOLS) + len(WRITE_TOOLS), len(READ_TOOLS), len(WRITE_TOOLS))
    stale = [
        f"{path.relative_to(REPO_ROOT)}: {match.group(0)}"
        for path in maintained_docs()
        for match in pattern.finditer(read(path))
        if tuple(int(group) for group in match.groups()) != expected
    ]
    assert not stale, f"stale MCP tool counts (expected {expected}): {stale}"


def test_no_doc_still_states_the_retired_major_minor_only_update_rule() -> None:
    # A PATCH release now notifies (docs/versioning.md). The dedicated-instance
    # README kept the old rule for a while because it lives outside docs/, so
    # scan every directory that carries maintained prose.
    root = DOCS.parent
    paths = [
        *DOCS.glob("*.md"),
        *(root / "deployments").rglob("*.md"),
        *(root / "skills").rglob("*.md"),
    ]
    retired = (
        "only when a client's `MAJOR.MINOR`",
        "a PATCH release is reported",
        "PATCH-only gap",
    )
    stale = [
        f"{path.relative_to(root)}: {phrase}"
        for path in paths
        for phrase in retired
        if phrase in " ".join(path.read_text(encoding="utf-8").split())
    ]
    assert not stale, f"docs still state the retired MAJOR.MINOR-only rule: {stale}"


_ORIENT_LABEL = "Orient me to this project"
_VIEWER_ORIENT_LABEL = "View project orientation"
_ORIENT_PATH = "/app/projects/<project-id>/onboarding"


def test_orient_checkpoint_pointers_agree_for_editors_and_viewers() -> None:
    # The setup guide, the MCP empty-project hint, and the onboarding doc all
    # send people to one web-app step, so a renamed button or moved route
    # must fail here rather than leave three stale pointers.
    pointers = {
        "setup guide": setup_guide_markdown(),
        "MCP hint": orientation_checkpoint_hint("<project-id>")["reason"],
        "member-onboarding.md": read(DOCS / "member-onboarding.md"),
    }
    stale = [
        name
        for name, text in pointers.items()
        if _ORIENT_LABEL not in text or _ORIENT_PATH not in text
    ]
    assert not stale, f"these point at the Orient checkpoint without its label or path: {stale}"
    for name, text in (*pointers.items(), ("agent-setup.md", read(AGENT_SETUP_DOC))):
        assert _VIEWER_ORIENT_LABEL in collapsed_whitespace(text), name
    for name, text in (
        ("agent policy", EMPTY_PROJECT_ORIENTATION_POLICY),
        ("lab-tracker skill", read(SKILL_PATH)),
    ):
        assert "a viewer needs edit access first" in collapsed_whitespace(text), name
