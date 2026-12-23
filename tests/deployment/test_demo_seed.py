from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from lab_tracker.app import create_app
from lab_tracker.cli import main
from lab_tracker.demo_seed import DEMO_PROJECT_NAME, seed_demo_data
from lab_tracker.golden_day import GOLDEN_DAY_CLARIFICATION, GOLDEN_DAY_PROVIDER
from lab_tracker.models import (
    AnalysisStatus,
    ClaimStatus,
    DatasetStatus,
    EntityType,
    GraphChangeSetStatus,
    GraphDraftMode,
    SessionType,
)
from tests.support.api import repository_backed_api
from tests.support.database import configure_app_database


def test_seed_demo_data_creates_representative_project_graph() -> None:
    api = repository_backed_api()

    result = seed_demo_data(api)

    assert result.created is True
    assert result.project_name == DEMO_PROJECT_NAME
    assert result.question_count == 1
    assert result.dataset_count == 1
    assert result.note_count == 1
    assert result.analysis_count == 1
    assert result.claim_count == 1
    assert result.visualization_count == 1

    sessions = api.list_sessions(project_id=result.project_id)
    notes = api.list_notes(project_id=result.project_id)
    datasets = api.list_datasets(project_id=result.project_id)
    analyses = api.list_analyses(project_id=result.project_id)
    claims = api.list_claims(project_id=result.project_id)
    visualizations = api.list_visualizations(project_id=result.project_id)

    assert sessions[0].session_type == SessionType.OPERATIONAL
    assert notes[0].targets[0].entity_type == EntityType.QUESTION
    assert datasets[0].status == DatasetStatus.COMMITTED
    assert datasets[0].commit_manifest.note_ids == [notes[0].note_id]
    assert datasets[0].commit_manifest.source_session_id == sessions[0].session_id
    assert analyses[0].status == AnalysisStatus.COMMITTED
    assert claims[0].status == ClaimStatus.SUPPORTED
    assert claims[0].supported_by_dataset_ids == [datasets[0].dataset_id]
    assert claims[0].supported_by_analysis_ids == [analyses[0].analysis_id]
    assert visualizations[0].related_claim_ids == [claims[0].claim_id]


def test_seed_demo_data_is_idempotent_by_default() -> None:
    api = repository_backed_api()
    first = seed_demo_data(api)

    second = seed_demo_data(api)

    assert second.created is False
    assert second.project_id == first.project_id
    assert len(api.list_projects()) == 1


def test_seed_demo_data_without_review_reports_no_batch() -> None:
    api = repository_backed_api()

    result = seed_demo_data(api)

    assert result.staged_note_count == 0
    assert result.review_change_set_id is None
    assert result.as_dict()["review_change_set_id"] is None


def test_seed_demo_with_review_stages_captures_and_a_ready_batch() -> None:
    api = repository_backed_api()

    result = seed_demo_data(api, with_review=True)

    assert result.created is True
    assert result.review_change_set_id is not None
    assert result.as_dict()["review_change_set_id"] == str(result.review_change_set_id)
    assert result.staged_note_count == 15
    change_set = api.get_graph_change_set(result.review_change_set_id)
    assert change_set.project_id == result.project_id
    assert change_set.status == GraphChangeSetStatus.READY
    assert change_set.draft_mode == GraphDraftMode.GRAPH_BATCH
    assert change_set.provider == GOLDEN_DAY_PROVIDER
    assert change_set.operations
    assert len(change_set.clarification_requests) == 2
    assert change_set.clarification_requests[0] == GOLDEN_DAY_CLARIFICATION
    assert change_set.review_assignee is not None


def test_seed_demo_with_review_adds_review_to_an_existing_demo_project() -> None:
    api = repository_backed_api()
    plain = seed_demo_data(api)
    assert plain.review_change_set_id is None

    reviewed = seed_demo_data(api, with_review=True)

    assert reviewed.created is False
    assert reviewed.project_id == plain.project_id
    assert reviewed.review_change_set_id is not None
    assert reviewed.staged_note_count == 15
    assert len(api.list_projects()) == 1


@pytest.fixture
def seed(monkeypatch, tmp_path, capsys):
    configure_app_database(monkeypatch, tmp_path, f"sqlite+pysqlite:///{tmp_path / 'demo.db'}")
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "false")

    def run(*options):
        main(["seed-demo", *options])
        return json.loads(capsys.readouterr().out)

    return run


def test_seed_demo_cli_reuses_the_saved_review_batch(seed):
    first = seed("--with-review")
    repeat = seed("--with-review", "--skip-migrations")
    assert first["created"] and not repeat["created"]
    assert repeat["project_id"] == first["project_id"]
    assert repeat["review_change_set_id"] == first["review_change_set_id"]
    project = first["project_id"]
    with TestClient(create_app()) as client:
        notes = client.get("/notes", params={"project_id": project, "status": "staged"})
        notes.raise_for_status()
        staged = notes.json()["data"]
        assert len(staged) == first["staged_note_count"] == repeat["staged_note_count"] == 15
        assert all(n["project_id"] == project and n["status"] == "staged" for n in staged)
        batches = client.get("/graph-drafts", params={"project_id": project})
        batches.raise_for_status()
        [batch] = batches.json()["data"]
        assert batch["change_set_id"] == first["review_change_set_id"]
        assert batch["status"] == "ready"


@pytest.mark.parametrize("environment", ["production", "local"])
def test_seed_demo_cli_leaves_guarded_database_untouched(seed, monkeypatch, environment, tmp_path):
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", environment)
    monkeypatch.setenv("LAB_TRACKER_AUTH_SECRET_KEY", "demo-guard-test-secret-0123456789abcdef")
    if environment == "production":
        monkeypatch.delenv("LAB_TRACKER_AUTH_ENABLED")
    else:
        monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "true")
    with pytest.raises(SystemExit, match="Refusing to seed demo data.*--allow-non-local"):
        seed()
    assert not (tmp_path / "demo.db").exists()


def test_seed_demo_cli_allows_explicit_duplicates_in_a_guarded_database(seed, monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "true")
    first = seed("--allow-non-local")
    duplicate = seed("--allow-non-local", "--allow-duplicates", "--skip-migrations")
    assert first["created"] and duplicate["created"]
    assert first["project_id"] != duplicate["project_id"]
    assert first["question_count"] == 1
    assert first["staged_note_count"] == 0
    assert first["review_change_set_id"] is None
