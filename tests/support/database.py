"""Set up isolated app databases using the migrations shipped in this checkout."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from lab_tracker.db import Base, configure_sqlite_engine
from tests.support.paths import REPO_ROOT


def alembic_config() -> Config:
    # Alembic mutates its config during a run. Give each migration a fresh one.
    return Config(str(REPO_ROOT / "alembic.ini"))


def create_test_engine(*args: Any, **kwargs: Any) -> Engine:
    """Configure only the engines that tests build outside the app."""
    engine = create_engine(*args, **kwargs)
    if engine.dialect.name == "sqlite":
        configure_sqlite_engine(engine)
    return engine


def configure_app_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, database_url: str
) -> None:
    monkeypatch.setenv("LAB_TRACKER_DATABASE_URL", database_url)
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", "local")
    monkeypatch.setenv("LAB_TRACKER_MAX_UPLOAD_BYTES", str(100 * 1024 * 1024))
    monkeypatch.setenv("LAB_TRACKER_FILE_STORAGE_PATH", str(tmp_path / "file-storage"))
    monkeypatch.setenv("LAB_TRACKER_NOTE_STORAGE_PATH", str(tmp_path / "note-storage"))
    monkeypatch.setenv("LAB_TRACKER_AUTH_SECRET_KEY", "test-secret")
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "true")
    # External-provider consent tests explicitly override this local endpoint.
    monkeypatch.setenv("LAB_TRACKER_OPENAI_BASE_URL", "http://127.0.0.1:9/v1")


def migrate_app_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, database_url: str
) -> None:
    configure_app_database(monkeypatch, tmp_path, database_url)
    command.upgrade(alembic_config(), "head")


def copy_app_database(template: Path, destination: Path) -> None:
    # SQLite backup includes committed WAL pages and gives each test its own file.
    with (
        closing(sqlite3.connect(template.as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(destination)) as target,
    ):
        source.backup(target)


def fail_next_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail one request at commit, leaving subsequent reads and retries functional."""
    original_commit = Session.commit

    def fail_once(self: Session) -> None:
        monkeypatch.setattr(Session, "commit", original_commit)
        raise RuntimeError("forced commit failure")

    monkeypatch.setattr(Session, "commit", fail_once)


@pytest.fixture
def db_session() -> Iterator[Session]:
    """A new in-memory database for one repository case."""
    engine = create_test_engine("sqlite+pysqlite:///:memory:")
    try:
        Base.metadata.create_all(bind=engine)
        with Session(engine, autoflush=False) as session:
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(migrated_sqlite_database_url: str) -> Iterator[sessionmaker[Session]]:
    """Independent sessions against one migrated database within a test."""
    engine = create_test_engine(
        migrated_sqlite_database_url, connect_args={"check_same_thread": False}
    )
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()
