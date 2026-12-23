"""Compare the demo review with the tips saved for the same recommendations."""

from __future__ import annotations

import json
from typing import Any

from lab_tracker.services.graph_draft_capture_setup import (
    resolve_capture_setup,
)
from tests.support.guides import (
    read,
)
from tests.support.paths import REPO_ROOT

_FRONTEND_SRC = REPO_ROOT / "src" / "lab_tracker" / "frontend_src"


_STATIC_DEMO_CAPTURE_SETUP = _FRONTEND_SRC / "shared" / "static-demo-capture-setup.json"


_CANDIDATE_FIELDS = (
    "kind",
    "gap",
    "detected",
    "note_ids",
    "note_count",
    "session_id",
    "session_label",
)


def _server_recorded(packet: dict[str, Any]) -> dict[str, Any] | None:
    """What the server records when the drafter picks exactly the demo's tips.

    Each demo tip is replayed as an offered candidate plus the drafter's pick
    through :func:`resolve_capture_setup`, so the server, not this test,
    supplies every guide field, the kind for the gap, and the explanation source.
    """

    tips = [tip for tip in packet.get("recommendations") or [] if isinstance(tip, dict)]
    candidates = [
        {"candidate_id": tip.get("recommendation_id")}
        | {field: tip.get(field) for field in _CANDIDATE_FIELDS}
        for tip in tips
    ]
    picks = [
        {
            "candidate_id": tip.get("recommendation_id"),
            "note_ids": tip.get("note_ids"),
            "explanation": tip.get("explanation"),
        }
        for tip in tips
    ]
    return resolve_capture_setup(candidates, picks)


def test_static_demo_capture_setup_is_what_the_server_records() -> None:
    # The Pages demo shows a sample tip without a server. Its whole packet must
    # equal the server's own result for the same picks, so the demo never shows
    # a step, command, link, or guide Lab Tracker would not record.
    packet = json.loads(read(_STATIC_DEMO_CAPTURE_SETUP))
    assert packet.get("recommendations"), (
        "the static demo carries no capture-setup tip, so this check checks nothing"
    )
    assert packet == _server_recorded(packet)
