from __future__ import annotations

import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from multiprocessing import get_context
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse

from lab_tracker.api import LabTrackerAPI
from lab_tracker.app import create_app
from lab_tracker.app_parts.runtime import (
    _background_api,
    _log_startup_config_summary,
)
from lab_tracker.config import Settings
from lab_tracker.db import Base, configure_sqlite_connection, get_engine
from lab_tracker.db_models import ProjectModel, QuestionModel
from lab_tracker.errors import ValidationError
from lab_tracker.store_authority_registry import StoreAuthorityRegistry
from tests.support.api import isolate_default_database_url
from tests.support.database import create_test_engine


@pytest.fixture(autouse=True)
def _database_outside_the_working_directory(monkeypatch, tmp_path) -> None:  # noqa: ANN001
    isolate_default_database_url(monkeypatch, tmp_path)


class _SessionSpy:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closes += 1


class _SessionFactorySpy:
    def __init__(self) -> None:
        self.sessions: list[_SessionSpy] = []

    def __call__(self) -> _SessionSpy:
        session = _SessionSpy()
        self.sessions.append(session)
        return session


class _RequestScopeRepositorySpy:
    def __init__(self, *, commit_error: BaseException | None = None) -> None:
        self.commit_error = commit_error
        self.commits = 0
        self.rollbacks = 0

    def commit(self) -> None:
        self.commits += 1
        if self.commit_error is not None:
            raise self.commit_error

    def rollback(self) -> None:
        self.rollbacks += 1


class _LoggerSpy:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, tuple[object, ...], dict[str, object]]] = []

    def info(self, message: str, *args: object, **kwargs: object) -> None:
        self.records.append(("info", message, args, kwargs))

    def warning(self, message: str, *args: object, **kwargs: object) -> None:
        self.records.append(("warning", message, args, kwargs))

    def error(self, message: str, *args: object, **kwargs: object) -> None:
        self.records.append(("error", message, args, kwargs))


def test_default_apps_in_this_module_leave_the_working_directory_alone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    working_directory = tmp_path / "cwd"
    working_directory.mkdir()
    monkeypatch.chdir(working_directory)

    with TestClient(create_app(verify_schema=False)) as client:
        assert client.get("/health").status_code == 200

    assert list(working_directory.iterdir()) == []


def test_db_session_middleware_commits_and_closes_on_success():
    app = create_app(verify_schema=False)
    factory = _SessionFactorySpy()
    app.state.db_session_factory = factory

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert len(factory.sessions) == 1
    session = factory.sessions[0]
    assert session.commits == 1
    assert session.rollbacks == 0
    assert session.closes == 1


def test_db_session_middleware_rolls_back_and_closes_on_error():
    app = create_app(verify_schema=False)
    factory = _SessionFactorySpy()
    app.state.db_session_factory = factory

    @app.get("/_test/fail")
    def fail_route():
        raise ValueError("intentional failure")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/_test/fail")

    assert response.status_code == 500
    assert len(factory.sessions) == 1
    session = factory.sessions[0]
    assert session.commits == 0
    assert session.rollbacks == 1
    assert session.closes == 1


def test_read_scope_release_rolls_back_and_closes_exactly_once():
    repository = _RequestScopeRepositorySpy()
    closed: list[str] = []
    events: list[str] = []
    scope = LabTrackerAPI().request_scope(
        repository,
        close=lambda: closed.append("closed"),
    )

    scope.__enter__()
    scope.api.run_after_commit(lambda: events.append("commit"))
    scope.api.run_after_rollback(lambda: events.append("rollback"))
    scope.release_read_scope()
    scope.release_read_scope()
    scope.__exit__(None, None, None)

    assert repository.commits == 0
    assert repository.rollbacks == 1
    assert closed == ["closed"]
    assert events == ["rollback"]


def test_request_scope_preserves_the_exact_store_authority_snapshot() -> None:
    repository = _RequestScopeRepositorySpy()
    registry = StoreAuthorityRegistry.deny_all()
    root_api = LabTrackerAPI(store_authority_registry=registry)

    scope = root_api.request_scope(repository)

    assert scope.api._store_authority_registry is registry
    assert scope.api.data_stores.store_authority_registry is registry


def test_background_api_preserves_the_exact_startup_store_authority_snapshot(
    app,
) -> None:
    registry = app.state.store_authority_registry
    with Session() as session:
        api = _background_api(app, session)

    assert api._store_authority_registry is registry
    assert api.data_stores.store_authority_registry is registry


def test_scope_commit_base_exception_rolls_back_before_close():
    repository = _RequestScopeRepositorySpy(commit_error=KeyboardInterrupt("stop"))
    closed: list[str] = []
    events: list[str] = []
    scope = LabTrackerAPI().request_scope(
        repository,
        close=lambda: closed.append("closed"),
    )

    scope.__enter__()
    scope.api.run_after_rollback(lambda: events.append("rollback"))
    with pytest.raises(KeyboardInterrupt, match="stop"):
        scope.commit()
    scope.__exit__(None, None, None)

    assert repository.commits == 1
    assert repository.rollbacks == 1
    assert closed == ["closed"]
    assert events == ["rollback"]


def test_unhandled_exceptions_return_error_envelope_and_log(monkeypatch):
    app = create_app(verify_schema=False)
    logger = _LoggerSpy()
    monkeypatch.setattr("lab_tracker.routes.errors._logger", logger)

    @app.get("/_test/unhandled")
    def unhandled_route():
        raise RuntimeError("intentional failure")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/_test/unhandled")

    assert response.status_code == 500
    assert response.json() == {
        "error": {
            "code": "internal_server_error",
            "message": "Internal server error.",
            "issues": None,
        }
    }
    assert logger.records
    level, message, args, kwargs = logger.records[0]
    assert level == "error"
    assert "Unhandled HTTP exception" in message
    assert args == ("GET", "/_test/unhandled", 500)
    assert "exc_info" in kwargs


def test_handled_lab_tracker_errors_are_logged(monkeypatch):
    app = create_app(verify_schema=False)
    logger = _LoggerSpy()
    monkeypatch.setattr("lab_tracker.routes.errors._logger", logger)

    @app.get("/_test/handled")
    def handled_route():
        raise ValidationError("bad request")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/_test/handled")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert logger.records
    level, message, args, kwargs = logger.records[0]
    assert level == "warning"
    assert "Handled HTTP error" in message
    assert args[:4] == ("GET", "/_test/handled", 422, "validation_error")
    assert str(args[4]) == "bad request"
    assert kwargs == {}


def _delete_project(database_url: str, project_id: str) -> None:
    engine = get_engine(Settings(database_url=database_url, _env_file=None))
    try:
        with engine.begin() as connection:
            result = connection.execute(
                delete(ProjectModel).where(ProjectModel.project_id == project_id)
            )
            assert result.rowcount == 1
    finally:
        engine.dispose()


def test_sqlite_project_deletion_also_removes_its_questions(tmp_path):
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'project.db'}",
        environment="local",
        auth_enabled=False,
        _env_file=None,
    )
    engine = get_engine(settings)
    try:
        Base.metadata.create_all(bind=engine)
        project_id = str(uuid4())
        question_id = str(uuid4())
        with Session(engine) as session:
            session.add(ProjectModel(project_id=project_id, name="Cascade project"))
            session.add(
                QuestionModel(
                    question_id=question_id,
                    project_id=project_id,
                    text="Does SQLite enforce cascades?",
                    question_type="descriptive",
                )
            )
            session.commit()
            assert session.get(QuestionModel, question_id) is not None

        # The deleting process must not inherit any listeners installed by pytest.
        engine.dispose()
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
            pool.submit(_delete_project, settings.database_url, project_id).result(timeout=30)

        with Session(engine) as session:
            assert session.get(ProjectModel, project_id) is None
            assert session.get(QuestionModel, question_id) is None
    finally:
        engine.dispose()


@pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "autocommit"),
    reason="sqlite3 modern transaction control starts in Python 3.12",
)
@pytest.mark.sqlite_modern
def test_sqlite_connection_configuration_allows_a_write_after_a_read(tmp_path) -> None:
    database = tmp_path / "modern.db"
    with closing(sqlite3.connect(database, autocommit=False)) as connection:
        configure_sqlite_connection(connection)
        connection.execute("CREATE TABLE records (value TEXT)")
        connection.execute("INSERT INTO records VALUES ('original')")
        connection.commit()

        assert connection.execute("SELECT value FROM records").fetchone() == ("original",)
        # A read must leave the writer free to acquire a fresh snapshot.
        with closing(sqlite3.connect(database)) as other:
            other.execute("UPDATE records SET value='newer'")
            other.commit()
        connection.execute("BEGIN IMMEDIATE")
        assert connection.execute("SELECT value FROM records").fetchone() == ("newer",)
        connection.execute("UPDATE records SET value='uncommitted'")
        connection.rollback()
        assert connection.execute("SELECT value FROM records").fetchone() == ("newer",)


def test_startup_config_summary_logs_environment_db_backend_and_auth(
    tmp_path,
    monkeypatch,
):
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'startup-summary.db'}",
        environment="local",
        auth_enabled=False,
        _env_file=None,
    )
    engine = get_engine(settings)
    logger = _LoggerSpy()
    monkeypatch.setattr("lab_tracker.app_parts.runtime._logger", logger)
    try:
        _log_startup_config_summary(settings, engine=engine, auth_enabled=False)
    finally:
        engine.dispose()

    assert logger.records == [
        (
            "info",
            "Lab Tracker startup: environment=%s database_backend=%s auth_enabled=%s",
            ("local", "sqlite", False),
            {},
        )
    ]


@pytest.mark.parametrize("source", ["app", "test"])
def test_sqlite_connections_support_concurrent_readers_and_writers(tmp_path, source):
    url = f"sqlite+pysqlite:///{tmp_path / 'reader.db'}"
    if source == "app":
        engine = get_engine(Settings(database_url=url, _env_file=None))
    else:
        engine = create_test_engine(url)
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
            assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            connection.exec_driver_sql("SELECT 1").all()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.rollback()
    finally:
        engine.dispose()


def test_db_session_middleware_runs_after_commit_actions_once():
    app = create_app(verify_schema=False)
    events: list[str] = []

    @app.get("/_test/after-commit")
    def after_commit_probe(request: Request):
        request_api = request.state.lab_tracker_api
        request_api.run_after_commit(lambda: events.append("commit"))
        request_api.run_after_rollback(lambda: events.append("rollback"))
        return {"status": "ok"}

    with TestClient(app) as client:
        response = client.get("/_test/after-commit")

    assert response.status_code == 200
    assert events == ["commit"]


def test_db_session_middleware_runs_after_rollback_actions_on_error_response():
    app = create_app(verify_schema=False)
    events: list[str] = []

    @app.get("/_test/after-rollback")
    def after_rollback_probe(request: Request):
        request_api = request.state.lab_tracker_api
        request_api.run_after_commit(lambda: events.append("commit"))
        request_api.run_after_rollback(lambda: events.append("rollback"))
        return JSONResponse(status_code=409, content={"error": "conflict"})

    with TestClient(app) as client:
        response = client.get("/_test/after-rollback")

    assert response.status_code == 409
    assert events == ["rollback"]


def test_db_session_middleware_runs_after_rollback_actions_on_exception():
    app = create_app(verify_schema=False)
    events: list[str] = []

    @app.get("/_test/after-rollback-exception")
    def after_rollback_exception_probe(request: Request):
        request_api = request.state.lab_tracker_api
        request_api.run_after_commit(lambda: events.append("commit"))
        request_api.run_after_rollback(lambda: events.append("rollback"))
        raise ValueError("intentional failure")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/_test/after-rollback-exception")

    assert response.status_code == 500
    assert events == ["rollback"]
