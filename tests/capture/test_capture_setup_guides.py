"""Check the links, commands, limits and destinations offered in capture tips."""

from __future__ import annotations

import json
import re
import shlex

from lab_tracker import capture_setup_catalog
from lab_tracker.capture_setup_catalog import (
    CAPTURE_SETUP_GUIDES,
    CaptureSetupGap,
    CaptureSetupKind,
)
from lab_tracker.services.graph_draft_capture_setup import (
    DETECTION_THRESHOLDS,
)
from lab_tracker_client import cli as lt_cli
from tests.support.guides import (
    DOCS,
    collapsed_whitespace,
    github_anchor,
    read,
)
from tests.support.paths import REPO_ROOT

_FRONTEND_SRC = REPO_ROOT / "src" / "lab_tracker" / "frontend_src"
_BACKTICKED_LT_COMMAND = re.compile(r"`(lt [^`]+)`")
_LT_COMMAND_PLACEHOLDERS = (
    ("LT-<code>", "LT-" + "A" * 26),
    ("<folder>", "acq"),
    ("<uuid>", "00000000-0000-4000-8000-000000000000"),
)


def _capture_setup_lt_commands() -> list[tuple[str, str]]:
    """``(gap, command)`` for every backticked `lt` command and every guide command."""

    commands: list[tuple[str, str]] = []
    for gap, guide in CAPTURE_SETUP_GUIDES.items():
        for text in (guide.title, *guide.steps):
            commands.extend((gap.value, found) for found in _BACKTICKED_LT_COMMAND.findall(text))
        if guide.command is not None:
            commands.append((gap.value, guide.command))
    return commands


def test_capture_setup_guides_link_existing_doc_headings() -> None:
    broken: list[str] = []
    for gap, guide in CAPTURE_SETUP_GUIDES.items():
        path, _, anchor = guide.doc.partition("#")
        doc = REPO_ROOT / path
        headings = re.findall(r"(?m)^#{1,6} (.+)$", read(doc)) if doc.is_file() else []
        if anchor not in {github_anchor(heading) for heading in headings}:
            broken.append(f"{gap.value}: {guide.doc}")
    assert not broken, f"capture-setup guides link missing doc headings: {broken}"


def test_capture_setup_guide_lt_commands_parse() -> None:
    commands = _capture_setup_lt_commands()
    assert commands, "the catalog names no `lt` command, so this check checks nothing"
    parser = lt_cli._build_parser()
    rejected: list[str] = []
    for gap, command in commands:
        concrete = command
        for placeholder, value in _LT_COMMAND_PLACEHOLDERS:
            concrete = concrete.replace(placeholder, value)
        argv = shlex.split(concrete)
        if "<" in concrete or argv[:1] != ["lt"]:
            rejected.append(f"{gap}: {command} (unfilled placeholder or not `lt`)")
            continue
        try:
            parser.parse_args(argv[1:])
        except SystemExit:
            rejected.append(f"{gap}: {command}")
    assert not rejected, f"capture-setup `lt` commands the parser rejects: {rejected}"


def test_capture_setup_guide_points_to_existing_components() -> None:
    # Visible labels are exercised by the UI tests in each feature.
    for gap, guide in CAPTURE_SETUP_GUIDES.items():
        for label, component in guide.ui_labels:
            assert (_FRONTEND_SRC / component).is_file(), (gap.value, label, component)


def test_review_page_examples_cover_every_app_destination_in_the_catalog() -> None:
    examples = json.loads(read(_FRONTEND_SRC / "test" / "capture-guide-paths.json"))
    assert examples == sorted({g.app_path for g in CAPTURE_SETUP_GUIDES.values() if g.app_path})


_SESSION_SUGGESTIONS_DOC = DOCS / "session-suggestions.md"
_CAPTURE_SETUP_DOC_CONSTANTS = (
    "MAX_CANDIDATES",
    "MAX_DEBRIEF_SESSIONS",
    "MAX_NOTE_IDS",
    "MAX_RECOMMENDATIONS",
    "EXPLANATION_MAX_CHARS",
    "THIN_CAPTURE_MAX_CHARS",
    "COOLDOWN_DAYS",
)


def test_capture_setup_doc_names_every_kind_and_gap() -> None:
    text = read(_SESSION_SUGGESTIONS_DOC)
    missing = [
        member.value
        for member in (*CaptureSetupKind, *CaptureSetupGap)
        if f"`{member.value}`" not in text
    ]
    assert not missing, f"docs/session-suggestions.md omits capture-setup kinds or gaps: {missing}"


def test_capture_setup_doc_states_the_catalog_bounds() -> None:
    # Each bound is written "<value> ... (`NAME`)", e.g. "at most 6 tips
    # (`MAX_RECOMMENDATIONS`)", and every mention must carry the current value,
    # so a page that states a bound twice cannot keep one stale copy.
    text = " ".join(read(_SESSION_SUGGESTIONS_DOC).split())
    stale: list[str] = []
    for name in _CAPTURE_SETUP_DOC_CONSTANTS:
        value = str(getattr(capture_setup_catalog, name))
        mentions = text.count(f"(`{name}`)")
        stated = re.findall(rf"(?<!\d)(\d+)[^().`\d]*\(`{name}`\)", text)
        if mentions == 0 or len(stated) != mentions or set(stated) != {value}:
            stale.append(f"{name}={value} (doc states {stated} in {mentions} mentions)")
    assert not stale, f"docs/session-suggestions.md states other capture-setup bounds: {stale}"


_GAP_TABLE_ROW = re.compile(
    r"^\| `(?P<kind>[a-z0-9_]+)` \| `(?P<gap>[a-z0-9_]+)` \|.*\| (?P<threshold>\d+)[^|]* \|$",
    re.MULTILINE,
)


def test_capture_setup_doc_gap_table_matches_the_catalog_and_thresholds() -> None:
    # One row per gap: its kind, and the "Detected at" count Lab Tracker's own
    # check uses (DETECTION_THRESHOLDS), so the table cannot drift from either.
    rows = {
        row["gap"]: (row["kind"], int(row["threshold"]))
        for row in _GAP_TABLE_ROW.finditer(read(_SESSION_SUGGESTIONS_DOC))
    }
    expected = {
        gap.value: (guide.kind.value, DETECTION_THRESHOLDS[gap])
        for gap, guide in CAPTURE_SETUP_GUIDES.items()
    }
    assert rows == expected


def test_watcher_guides_use_the_same_link_code_prefix_as_the_app() -> None:
    from lab_tracker_client.session_context import LINK_CODE_PREFIX

    expected = f"The app shows and copies each session's link code as `{LINK_CODE_PREFIX}<code>`"
    for doc in (DOCS / "watch-folder-capture.md", DOCS / "retained-v1-surface.md"):
        assert expected in collapsed_whitespace(read(doc)), doc.name
