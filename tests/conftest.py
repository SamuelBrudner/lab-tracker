from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine.url import make_url

from lab_tracker.app import create_app
from lab_tracker.auth import Role
from lab_tracker.config import Settings
from tests.support.accounts import TestUser, register_test_user
from tests.support.database import (
    configure_app_database,
    copy_app_database,
    migrate_app_database,
)
from tests.support.database import (
    db_session as db_session,
)
from tests.support.database import (
    session_factory as session_factory,
)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Check indirect fixture use before -k or -m can hide a missing CI marker."""
    unmarked = [
        item.nodeid
        for item in items
        if "migrated_postgres_database_url" in getattr(item, "fixturenames", ())
        and item.get_closest_marker("postgres") is None
    ]
    if unmarked:
        raise pytest.UsageError("Add @pytest.mark.postgres to " + ", ".join(unmarked))


@pytest.fixture(autouse=True)
def _isolate_operator_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep local settings out of the app. Tests can opt into background processing."""

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # A developer's MCP token, target and hosted write policy must never reach
    # a test client or a subprocess. Each test opts in to its own settings.
    for name in list(os.environ):
        if name.startswith("LAB_TRACKER_MCP_"):
            monkeypatch.delenv(name)
    # A real shell overrides even an explicit test dotenv file. Do not
    # disturb per-test config and skill homes, or the native runner inputs.
    for suffix in (
        "GRAPH_DRAFT_BACKGROUND_ENABLED",
        "BASE_URL",
        "PUBLIC_BASE_URL",
        "CANONICAL_BASE_URL",
        "AUTH_PUBLIC_VIEWER_REGISTRATION_ENABLED",
        "AUTH_RATE_LIMIT_ATTEMPTS",
        "AUTH_RATE_LIMIT_WINDOW_SECONDS",
        "BOOTSTRAP_ADMIN_TOKEN_DISCLOSURE",
        "RESOLVER_HTTP_ALLOWED_AUTHORITIES",
        "RESOLVER_HTTP_ALLOWED_NETWORKS",
        "RESOLVER_HTTP_DEADLINE_SECONDS",
        "RESOLVER_SUBPROCESS_DEADLINE_SECONDS",
    ):
        monkeypatch.delenv(f"LAB_TRACKER_{suffix}", raising=False)


@pytest.fixture(autouse=True)
def _drain_test_db_resources() -> Iterator[None]:
    """Close and dispose every test-owned engine/session after each test.

    repository_backed_api (and the two hand-rolled builders) enroll their
    in-memory SQLite engine/session in a registry; draining here on both success
    and failure keeps connections from leaking as GC-time ResourceWarnings.
    """

    from tests.support.api import drain_test_resources

    try:
        yield
    finally:
        drain_test_resources()


@pytest.fixture(autouse=True)
def _isolate_lab_tracker_home(tmp_path_factory, monkeypatch):
    """Keep every test away from the developer's real machine-level state.

    init/update/hooks record into ~/.lab-tracker/applied-repos.json,
    from_env reads ~/.lab-tracker/config.json, and --install-skills writes
    into agent skill homes — none of which a test run may touch or observe.
    Tests that care about these paths override the env vars themselves.
    """

    home = tmp_path_factory.mktemp("lt-isolated-home")
    # Git commands in a throwaway repo can still install hooks in a shared
    # core.hooksPath. Never inherit the operator's config or repository.
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(home / "lab-tracker"))
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(home / "skills"))


@pytest.fixture
def offline_server(monkeypatch):
    """Report the Lab Tracker server as unreachable without any network I/O.

    ``lt doctor`` now probes ``GET /health``; tests that only care about drift or
    the install must not touch whatever happens to listen on the default
    address (a developer's own dev server, for one).
    """

    from lab_tracker_client import setup as setup_helpers

    monkeypatch.setattr(
        setup_helpers,
        "probe_health_diagnostics",
        lambda _url: {
            "reachable": False,
            "diagnosis": "tcp_connection_failed",
            "detail": "A TCP connection could not be established.",
            "next_step": "Check the server address and port.",
        },
    )


@dataclass(frozen=True)
class ScopedProjectMember:
    member_headers: dict[str, str]
    member_user_id: str
    member_username: str
    visible_project_id: str
    hidden_project_id: str


def _create_test_project(
    client: TestClient,
    headers: dict[str, str],
    name: str,
) -> str:
    response = client.post("/projects", json={"name": name}, headers=headers)
    assert response.status_code == 201
    return response.json()["data"]["project_id"]


@pytest.fixture()
def sqlite_database_url(tmp_path) -> str:
    db_path = tmp_path / "integration.db"
    return f"sqlite+pysqlite:///{db_path}"


@pytest.fixture()
def migrated_sqlite_database_url(
    monkeypatch,
    sqlite_database_url: str,
    tmp_path,
) -> str:
    migrate_app_database(monkeypatch, tmp_path, sqlite_database_url)
    return sqlite_database_url


@pytest.fixture()
def migrated_postgres_database_url(monkeypatch, tmp_path) -> Iterator[str]:
    base_database_url = os.getenv("LAB_TRACKER_POSTGRES_TEST_DATABASE_URL")
    if not base_database_url:
        pytest.skip("LAB_TRACKER_POSTGRES_TEST_DATABASE_URL is not set")

    normalized_base_url = _normalize_postgres_url(base_database_url)
    base_url = make_url(normalized_base_url)
    database_name = f"lab_tracker_test_{uuid4().hex}"
    admin_url = base_url.set(database=base_url.database or "postgres")
    target_url = base_url.set(database=database_name)
    admin_engine = create_engine(
        admin_url.render_as_string(hide_password=False),
        future=True,
        isolation_level="AUTOCOMMIT",
    )
    try:
        with admin_engine.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    finally:
        admin_engine.dispose()

    target_database_url = target_url.render_as_string(hide_password=False)
    try:
        migrate_app_database(monkeypatch, tmp_path, target_database_url)
        yield target_database_url
    finally:
        cleanup_engine = create_engine(
            admin_url.render_as_string(hide_password=False),
            future=True,
            isolation_level="AUTOCOMMIT",
        )
        try:
            with cleanup_engine.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'))
        finally:
            cleanup_engine.dispose()


def _normalize_postgres_url(value: str) -> str:
    cleaned = value.strip()
    if cleaned.startswith("postgres://"):
        return f"postgresql+psycopg://{cleaned.removeprefix('postgres://')}"
    if cleaned.startswith("postgresql://"):
        return f"postgresql+psycopg://{cleaned.removeprefix('postgresql://')}"
    return cleaned


def _app_with_disposed_engine(application):
    """Yield a created app and release its runtime resources on teardown.

    create_app builds an engine that is only disposed by the app's lifespan
    shutdown. Tests that use the `app` fixture directly (their own bare
    TestClient, or app.state access) never run that shutdown, so dispose the
    engine and remove the app-owned Git health directory here. Both operations
    are idempotent with lifespan shutdown.
    """

    try:
        yield application
    finally:
        engine = getattr(application.state, "db_engine", None)
        cleanup_git_health_workdir = getattr(
            application.state,
            "cleanup_git_health_workdir",
            None,
        )
        try:
            if engine is not None:
                engine.dispose()
        finally:
            if cleanup_git_health_workdir is not None:
                cleanup_git_health_workdir()


@pytest.fixture(scope="session")
def _empty_app_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Migrate once in each worker. No test opens the template as its app database."""
    folder = tmp_path_factory.mktemp("app-template")
    template = folder / "template.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(Settings.model_config, "env_file", None)
        migrate_app_database(patch, folder, f"sqlite+pysqlite:///{template}")
    return template


@pytest.fixture()
def app(_empty_app_database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database = tmp_path / "integration.db"
    copy_app_database(_empty_app_database, database)
    configure_app_database(monkeypatch, tmp_path, f"sqlite+pysqlite:///{database}")
    yield from _app_with_disposed_engine(create_app())


@pytest.fixture()
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def postgres_app(migrated_postgres_database_url: str):
    yield from _app_with_disposed_engine(create_app())


@pytest.fixture()
def postgres_client(postgres_app):
    with TestClient(postgres_app) as test_client:
        yield test_client


@pytest.fixture()
def store_grant(app) -> None:
    """Authorize the exact store declared by a test using the test grant ID."""
    from tests.support.api import install_exact_candidate_store_authority

    install_exact_candidate_store_authority(app)


@pytest.fixture()
def postgres_store_grant(postgres_app) -> None:
    from tests.support.api import install_exact_candidate_store_authority

    install_exact_candidate_store_authority(postgres_app)


@pytest.fixture()
def admin_auth_headers(client: TestClient) -> dict[str, str]:
    return register_test_user(client, role=Role.ADMIN, username_prefix="admin").headers


@pytest.fixture()
def postgres_admin_auth_headers(postgres_client: TestClient) -> dict[str, str]:
    return register_test_user(postgres_client, role=Role.ADMIN, username_prefix="pg-admin").headers


@pytest.fixture()
def viewer_user(client: TestClient) -> TestUser:
    return register_test_user(client, username_prefix="viewer")


@pytest.fixture()
def scoped_project_member(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> ScopedProjectMember:
    member = register_test_user(client, username_prefix="scoped-member")
    visible_project_id = _create_test_project(
        client,
        admin_auth_headers,
        "Scoped visible project",
    )
    hidden_project_id = _create_test_project(
        client,
        admin_auth_headers,
        "Scoped hidden project",
    )
    membership_response = client.post(
        f"/projects/{visible_project_id}/members",
        json={"user_id": member.user_id, "role": "viewer"},
        headers=admin_auth_headers,
    )
    assert membership_response.status_code == 201
    return ScopedProjectMember(
        member_headers=member.headers,
        member_user_id=member.user_id,
        member_username=member.username,
        visible_project_id=visible_project_id,
        hidden_project_id=hidden_project_id,
    )
