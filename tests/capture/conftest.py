"""Opt-in fixtures for notebook captures and their saved revisions."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from lab_tracker_client import autotrack
from lab_tracker_client.figure import _reset_figure_capture_state_for_tests
from tests.capture.notebook_helpers import FakeFigure, FakeShell


@pytest.fixture
def ipython(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A fake running IPython kernel plus a fake matplotlib.figure module."""

    shell = FakeShell()
    ipython_module = types.ModuleType("IPython")
    ipython_module.get_ipython = lambda: shell  # type: ignore[attr-defined]
    ipython_module.version_info = (9, 0, 0)  # type: ignore[attr-defined]
    matplotlib = types.ModuleType("matplotlib")
    figure = types.ModuleType("matplotlib.figure")
    figure.Figure = FakeFigure  # type: ignore[attr-defined]
    matplotlib.figure = figure  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "IPython", ipython_module)
    monkeypatch.setitem(sys.modules, "matplotlib", matplotlib)
    monkeypatch.setitem(sys.modules, "matplotlib.figure", figure)
    for key in (
        "LAB_TRACKER_AUTOTRACK",
        "LAB_TRACKER_SESSION_ID",
        "LAB_TRACKER_PROJECT_ID",
        "LAB_TRACKER_WATCH_OUTBOX",
        "LAB_TRACKER_WATCH_CONFIG",
        "LAB_TRACKER_SESSION_CONTEXT",
        "JPY_SESSION_NAME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "lt-config"))
    _reset_figure_capture_state_for_tests()
    yield shell
    autotrack(False)
    _reset_figure_capture_state_for_tests()
