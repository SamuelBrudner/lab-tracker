"""Check the database and browser visible to a user starting the local server."""

import sqlite3
from contextlib import closing, nullcontext
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from lab_tracker.cli import serve_app
from tests.support.database import alembic_config, configure_app_database


@pytest.fixture
def old_database(tmp_path, monkeypatch):
    database = tmp_path / "previous.db"
    backups = tmp_path / "snapshots"
    configure_app_database(monkeypatch, tmp_path, f"sqlite+pysqlite:///{database}")
    monkeypatch.setenv("LAB_TRACKER_BACKUP_PATH", str(backups))
    command.upgrade(alembic_config(), "0001_initial")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "INSERT INTO projects (project_id, name, created_at, updated_at) "
            "VALUES (?, 'Existing project', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (str(uuid4()),),
        )
    return database, backups


def _read_project(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT name FROM projects").fetchall() == [("Existing project",)]
        return db.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def test_serve_app_preserves_the_original_and_upgrades_before_serving(old_database):
    database, backups = old_database
    served = []

    def run(app, **options):
        [backup] = backups.glob("*.sqlite3")
        assert _read_project(backup) == "0001_initial"
        assert (
            _read_project(database)
            == ScriptDirectory.from_config(alembic_config()).get_current_head()
        )
        served.append((app, options))

    serve_app(port=8123, reload=True, open_browser=False, server_runner=run)
    assert served == [("lab_tracker.asgi:app", {"host": "127.0.0.1", "port": 8123, "reload": True})]


def test_failed_upgrade_leaves_a_readable_backup_and_never_serves(old_database):
    database, backups = old_database
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE alembic_version SET version_num = 'unknown_revision'")

    with pytest.raises(CommandError, match="unknown_revision"):
        serve_app(open_browser=False, server_runner=lambda *a, **kw: pytest.fail("server started"))

    [backup] = backups.glob("*.sqlite3")
    assert _read_project(database) == _read_project(backup) == "unknown_revision"


def test_browser_opens_the_app_only_when_the_listener_is_ready(monkeypatch):
    first_probe = Event()
    ready = Event()
    opened = Event()
    probes = []
    visits = []

    def probe(url, **kwargs):
        probes.append(url)
        status = 200 if ready.is_set() else 503
        first_probe.set()
        return nullcontext(SimpleNamespace(status=status))

    def visit(url):
        visits.append(url)
        opened.set()

    def run(app, **options):
        assert first_probe.wait(timeout=5)
        assert visits == []
        ready.set()
        assert opened.wait(timeout=5)

    monkeypatch.setattr("urllib.request.urlopen", probe)
    serve_app(port=8123, run_migrations=False, browser_opener=visit, server_runner=run)
    assert set(probes) == {"http://127.0.0.1:8123/health"}
    assert visits == ["http://127.0.0.1:8123/app"]


def test_serve_app_can_skip_migrations_and_browser(old_database):
    database, backups = old_database
    served = []
    visits = []
    serve_app(
        host="0.0.0.0",
        insecure_allow_lan=True,
        open_browser=False,
        browser_opener=visits.append,
        run_migrations=False,
        server_runner=lambda app, **options: served.append(options["host"]),
    )
    assert served == ["0.0.0.0"]
    assert not visits
    assert not list(backups.glob("*.sqlite3"))
    assert _read_project(database) == "0001_initial"


def test_serve_app_refuses_lan_bind_when_auth_is_disabled(monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", "local")
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "false")
    with pytest.raises(SystemExit, match="Refusing to bind Lab Tracker"):
        serve_app(
            host="0.0.0.0",
            open_browser=False,
            run_migrations=False,
            server_runner=lambda *a, **kw: pytest.fail("server started"),
        )
