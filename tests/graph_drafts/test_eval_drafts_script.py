from __future__ import annotations

import importlib.util
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from types import ModuleType

import pytest
from sqlalchemy import event

from lab_tracker.graph_drafting import BATCH_PROMPT_VERSION, GraphDraftingError
from tests.support.paths import REPO_ROOT

SCRIPT_PATH = REPO_ROOT / "scripts" / "eval-drafts.py"


@pytest.fixture
def script(monkeypatch) -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("eval_drafts", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Hold the real connections so garbage collection cannot hide a leak.
    connections: list[sqlite3.Connection] = []
    create_engine = module.create_engine

    def tracked_engine(*args, **kwargs):
        engine = create_engine(*args, **kwargs)
        event.listen(engine, "connect", lambda connection, _: connections.append(connection))
        return engine

    monkeypatch.setattr(module, "create_engine", tracked_engine)
    yield module

    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_scripted_provider_scores_perfectly(script, capsys) -> None:
    exit_code = script.main(["--provider", "scripted", "--json"])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["provider"] == "golden-day"
    assert payload["model"] == "scripted-v1"
    assert payload["prompt_version"] == BATCH_PROMPT_VERSION
    assert payload["mean_link_precision"] == 1.0
    assert payload["mean_link_recall"] == 1.0
    assert payload["mean_duplicate_create_rate"] == 0.0
    assert len(payload["runs"]) == 1
    assert payload["runs"][0]["operation_count"] > 0


def test_repeat_reports_each_run(script, capsys) -> None:
    assert script.main(["--repeat", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["runs"]) == 2
    assert all(run["operation_count"] > 0 for run in payload["runs"])


def test_summary_combines_different_results_in_either_order(script) -> None:
    baseline = script.run_once("scripted")
    metrics = (
        "link_precision",
        "link_recall",
        "duplicate_create_rate",
        "clarification_rate",
        "clarification_recall",
        "ambiguity_link_rate",
        "proposal_precision",
        "proposal_recall",
    )
    low = replace(baseline, **{name: i / 32 for i, name in enumerate(metrics)})
    high = replace(baseline, **{name: (i + 16) / 32 for i, name in enumerate(metrics)})
    for runs in ([low, high], [high, low]):
        result = script.summarize(runs)
        for i, name in enumerate(metrics):
            assert [row[name] for row in result["runs"]] == [getattr(run, name) for run in runs]
            assert result[f"mean_{name}"] == (i + 8) / 32


def test_live_provider_without_configuration_fails_loud(script, monkeypatch, capsys) -> None:
    def unavailable(_settings):
        raise GraphDraftingError("Unknown graph_draft_provider 'nope'.")

    monkeypatch.setattr(script, "make_graph_draft_client", unavailable)

    exit_code = script.main(["--provider", "live", "--json"])

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Could not build the live draft client" in captured.err
    assert "Unknown graph_draft_provider" in captured.err
    assert "Traceback" not in captured.err
