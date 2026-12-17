"""Set up isolated app databases using the migrations shipped in this checkout."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from tests.support.paths import REPO_ROOT


def alembic_config() -> Config:
    # Alembic mutates its config during a run. Give each migration a fresh one.
    return Config(str(REPO_ROOT / "alembic.ini"))


def migrate_app_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, database_url: str
) -> None:
    monkeypatch.setenv("LAB_TRACKER_DATABASE_URL", database_url)
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", "local")
    monkeypatch.setenv("LAB_TRACKER_FILE_STORAGE_PATH", str(tmp_path / "file-storage"))
    monkeypatch.setenv("LAB_TRACKER_NOTE_STORAGE_PATH", str(tmp_path / "note-storage"))
    monkeypatch.setenv("LAB_TRACKER_AUTH_SECRET_KEY", "test-secret")
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "true")
    # External-provider consent tests explicitly override this local endpoint.
    monkeypatch.setenv("LAB_TRACKER_OPENAI_BASE_URL", "http://127.0.0.1:9/v1")

    command.upgrade(alembic_config(), "head")
