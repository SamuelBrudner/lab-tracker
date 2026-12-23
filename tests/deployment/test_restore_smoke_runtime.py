"""Run the real deployment scripts in a private tree with disposable local services."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

import pytest

from tests.support.paths import REPO_ROOT as ROOT

REVISION = "a" * 40
OLD_IMAGE = "sha256:" + "b" * 64
NEW_IMAGE = f"sample-app:sha-{REVISION}"
PAYLOAD = b"saved capture\x00\xff"

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(os.name == "nt", reason="POSIX deployment scripts"),
]


def _executable(path, body):
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o700)


@pytest.fixture
def deployment(tmp_path):
    root = tmp_path / "test checkout"
    scripts = root / "deployments" / "dedicated-instance"
    scripts.mkdir(parents=True)
    for script in (ROOT / "deployments/dedicated-instance").glob("*.sh"):
        shutil.copy2(script, scripts)
    (root / "pyproject.toml").write_text('version = "1.2.3"\n')
    (scripts / "provider").mkdir()
    (scripts / "provider/.env").write_text("DEDICATED_OPENAI_API_KEY=test-only\n")
    (scripts / ".env").write_text(
        """DEDICATED_COMPOSE_PROJECT_NAME=sample
DEDICATED_APP_NAME=trial
DEDICATED_PUBLIC_BASE_URL=https://trial.invalid
DEDICATED_HOST_PORT=8765
DEDICATED_RELEASE_HEALTH_ATTEMPTS=2
DEDICATED_RELEASE_HEALTH_INTERVAL_SECONDS=1
DEDICATED_RELEASE_CONNECT_TIMEOUT_SECONDS=1
DEDICATED_RELEASE_MAX_TIME_SECONDS=1
DEDICATED_POSTGRES_DB=study
DEDICATED_POSTGRES_USER=local
DEDICATED_POSTGRES_PASSWORD=test-only
"""
    )
    for file in [scripts / ".env", scripts / "provider/.env"]:
        file.chmod(0o600)

    state = tmp_path / "state"
    data = state / "scratch/app-data"
    data.mkdir(parents=True)
    (data / "sample.bin").write_bytes(PAYLOAD)
    (state / "image").write_text(OLD_IMAGE)
    with closing(sqlite3.connect(state / "source.db")) as db:
        db.executescript("""
            CREATE TABLE alembic_version (version_num TEXT);
            INSERT INTO alembic_version VALUES ('v2');
            CREATE TABLE users (username TEXT);
            INSERT INTO users VALUES ('casey');
        """)

    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    shutil.copyfile(ROOT / "tests/fixtures/dedicated_docker.py", tools / "docker.py")
    _executable(tools / "docker", 'exec python3 -S "$0.py" "$@"')
    _executable(tools / "sleep", "exit 0")
    # A fast retry should get a fresh checkpoint name even within one wall-clock second.
    _executable(tools / "date", 'echo "${TEST_TIMESTAMP:-20260407120000}"')
    _executable(
        tools / "git",
        """
shift 2  # Drop -C and the checkout path before matching the Git command.
case "$*" in
    *status*) [ "${FAULT:-}" != git-status ] || exit 128; echo "${DIRTY:-}" ;;
    *archive*) echo "source archive"; [ "${FAULT:-}" != git-archive ] || exit 128 ;;
    *upstream*) echo origin/main ;;
    *origin/main*) echo "${UPSTREAM:-$REVISION}" ;;
    *HEAD*) echo "$REVISION" ;;
    *) exit 1 ;;
esac
""",
    )
    _executable(
        tools / "curl",
        """
case "$*:${FAULT:-}" in
    *127.0.0.1*:local|*trial.invalid*:public|*trial.invalid*:rollback) exit 1 ;;
    *trial.invalid*:revision) REVISION=cccccccccccccccccccccccccccccccccccccccc ;;
esac
printf '{"status":"ok","app":{"name":"trial","environment":"production","source_revision":"%s"}}' \
  "$REVISION"
""",
    )

    def run(name, *args, **extra):
        return subprocess.run(
            ["sh", scripts / name, *args],
            cwd=tmp_path,
            env={
                "PATH": f"{tools}:/usr/bin:/bin",
                "DEPLOY_STATE": str(state),
                "TMPDIR": str(tmp_path),
                "REVISION": REVISION,
                **extra,
            },
            capture_output=True,
            text=True,
            timeout=45,
        )

    return run, state, scripts


def _checkpoint(run, **options):
    result = run("backup.sh", **options)
    assert result.returncode == 0, result.stderr
    return Path(
        next(
            s.removeprefix("BACKUP_DIR=")
            for s in result.stdout.splitlines()
            if s.startswith("BACKUP_DIR=")
        )
    )


def _assert_clean(state):
    assert not (state / "paused").exists()
    assert {p.name for p in (state / "scratch").iterdir()} == {"app-data"}


@pytest.fixture
def private_postgres(tmp_path):
    """Start a cluster for this test only, reachable through a private socket."""
    initdb = shutil.which("initdb")
    if not initdb:
        pytest.skip("PostgreSQL server tools are required for a real dump and restore")
    data = tmp_path / "cluster"
    # Pytest paths can exceed the Unix socket path limit.
    with tempfile.TemporaryDirectory(prefix="lt-pg-") as socket_dir:
        env = {
            "PATH": f"{Path(initdb).parent}:{tmp_path / 'bin'}:/usr/bin:/bin",
            "PGHOST": socket_dir,
            "PGUSER": "local",
            "POSTGRES_USER": "local",
            "POSTGRES_DB": "study",
        }
        subprocess.run(
            [initdb, "-D", data, "-U", "local", "-A", "trust", "--no-locale", "-E", "UTF8"],
            env=env,
            check=True,
            timeout=45,
        )
        control = ["pg_ctl", "-D", data, "-w"]
        options = f"-h '' -k {shlex.quote(socket_dir)}"
        subprocess.run(
            [*control, "-l", tmp_path / "postgres.log", "-o", options, "start"],
            env=env,
            check=True,
            timeout=75,
        )
        try:
            subprocess.run(["createdb", "study"], env=env, check=True, timeout=15)
            yield env
        finally:
            subprocess.run([*control, "-m", "fast", "stop"], env=env, check=True, timeout=75)


@pytest.mark.postgres
def test_dedicated_checkpoint_restores_its_postgres_record_and_attachment(
    deployment, private_postgres
):
    run, state, _ = deployment

    def query(database, sql):
        return subprocess.run(
            ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database, "-c", sql],
            env=private_postgres,
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        ).stdout.strip()

    query(
        "study",
        """
        CREATE TABLE alembic_version (version_num text);
        INSERT INTO alembic_version VALUES ('v2');
        CREATE TABLE users (username text);
        INSERT INTO users VALUES ('casey');
        CREATE TABLE notes (author text, attachment text);
        INSERT INTO notes VALUES ('casey', 'sample.bin');
    """,
    )
    checkpoint = _checkpoint(run, **private_postgres)
    query("study", "DELETE FROM notes")
    original = state / "scratch/app-data/sample.bin"
    original.write_bytes(b"new version")

    result = run("restore-smoke.sh", checkpoint, **private_postgres)
    assert result.returncode == 0, result.stderr
    database = (state / "restored-name").read_text()
    assert query(database, "SELECT author, attachment FROM notes") == "casey|sample.bin"
    assert (state / "restored.bin").read_bytes() == PAYLOAD
    assert query("study", "SELECT count(*) FROM notes") == "0"
    assert original.read_bytes() == b"new version"
    _assert_clean(state)


@pytest.mark.parametrize("fault", ["dump", "archive"])
def test_failed_backup_resumes_the_app_without_publishing(deployment, fault):
    run, state, scripts = deployment
    result = run("backup.sh", FAULT=fault)
    assert result.returncode != 0
    assert "BACKUP_DIR=" not in result.stdout
    _assert_clean(state)
    checkpoints = scripts.parents[1] / "backups/dedicated-instance/sample"
    for partial in checkpoints.iterdir():
        assert partial.name.endswith(".partial")
        assert run("restore-smoke.sh", partial).returncode != 0


def test_backup_protects_and_verifies_both_parts_of_the_checkpoint(deployment):
    run, state, _ = deployment
    path = _checkpoint(run)
    _assert_clean(state)
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    manifest = path / "MANIFEST.sha256"
    expected = {
        f"{hashlib.sha256((path / name).read_bytes()).hexdigest()}  {name}"
        for name in ["postgres.dump", "app-data.tar.gz"]
    }
    assert set(manifest.read_text().splitlines()) == expected
    for asset in path.iterdir():
        assert stat.S_IMODE(asset.stat().st_mode) == 0o600
    with tarfile.open(path / "app-data.tar.gz") as archive:
        assert archive.extractfile("./sample.bin").read() == PAYLOAD

    # A corrupt archive must be rejected even if the database is valid.
    with (path / "app-data.tar.gz").open("ab") as file:
        file.write(b"changed")
    assert run("restore-smoke.sh", path).returncode != 0
    _assert_clean(state)


@pytest.mark.parametrize("asset", ["postgres.dump", "app-data.tar.gz"])
@pytest.mark.parametrize("manifest", ["complete", "missing_entry"])
def test_restore_rejects_a_valid_file_from_another_checkpoint(deployment, asset, manifest):
    run, state, _ = deployment
    first = _checkpoint(run)
    (state / "scratch/app-data/sample.bin").write_bytes(b"new file")
    with closing(sqlite3.connect(state / "source.db")) as db, db:
        db.execute("UPDATE users SET username = 'second'")
    second = _checkpoint(run, TEST_TIMESTAMP="20260407120001")
    shutil.copyfile(second / asset, first / asset)
    if manifest == "missing_entry":
        path = first / "MANIFEST.sha256"
        kept = [line for line in path.read_text().splitlines() if asset not in line]
        path.write_text("\n".join(kept) + "\n")

    result = run("restore-smoke.sh", first)
    assert result.returncode != 0
    if manifest == "missing_entry":
        assert "manifest" in result.stderr.lower()
    assert not (state / "restored.db").exists()
    assert not (state / "restored.bin").exists()
    _assert_clean(state)


def test_restore_reports_leftover_volumes_and_can_be_cleaned_up(deployment, tmp_path):
    run, state, _ = deployment
    path = _checkpoint(run)
    result = run("restore-smoke.sh", path, FAULT="cleanup")
    assert result.returncode != 0
    assert "Disposable restore succeeded" not in result.stdout
    remaining = [p.name for p in (state / "scratch").iterdir() if p.name != "app-data"]
    assert len(remaining) == 2
    for name in remaining:
        assert name in result.stderr
    subprocess.run(
        [sys.executable, tmp_path / "bin/docker.py", "volume", "rm", *remaining],
        env={"DEPLOY_STATE": str(state)},
        check=True,
    )
    _assert_clean(state)
    assert run("restore-smoke.sh", path).returncode == 0
    _assert_clean(state)


@pytest.mark.parametrize("env_name", [".env", "provider/.env"])
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
def test_public_settings_cannot_start_a_backup(deployment, env_name, mode):
    run, state, scripts = deployment
    (scripts / env_name).chmod(mode)
    result = run("backup.sh")
    assert result.returncode != 0
    assert env_name in result.stderr
    assert not (scripts.parents[1] / "backups").exists()
    _assert_clean(state)


@pytest.mark.parametrize("options", [{"READY_AFTER": "4"}, {"CONNECTION_FAILURES": "2"}])
def test_restore_recovers_the_snapshot_after_transient_failures(deployment, options):
    run, state, _ = deployment
    path = _checkpoint(run)
    (state / "scratch/app-data/sample.bin").write_bytes(b"changed after backup")
    with closing(sqlite3.connect(state / "source.db")) as db, db:
        db.execute("DELETE FROM users")

    result = run("restore-smoke.sh", path, **options)
    assert result.returncode == 0, result.stderr
    assert "Disposable restore succeeded" in result.stdout
    with closing(sqlite3.connect(state / "restored.db")) as db:
        assert db.execute("SELECT username FROM users").fetchall() == [("casey",)]
    assert (state / "restored.bin").read_bytes() == PAYLOAD
    assert (state / "scratch/app-data/sample.bin").read_bytes() == b"changed after backup"
    _assert_clean(state)


@pytest.mark.parametrize(
    "fault", ["restore", "extract", "empty database", "missing revision", "empty archive"]
)
def test_unusable_restore_fails_and_cleans_up(deployment, fault):
    run, state, _ = deployment
    if fault == "empty database":
        with closing(sqlite3.connect(state / "source.db")) as db, db:
            db.execute("DELETE FROM users")
    if fault == "missing revision":
        with closing(sqlite3.connect(state / "source.db")) as db, db:
            db.execute("DELETE FROM alembic_version")
    if fault == "empty archive":
        (state / "scratch/app-data/sample.bin").unlink()
    result = run("restore-smoke.sh", _checkpoint(run), FAULT=fault)
    assert result.returncode != 0
    assert "Disposable restore succeeded" not in result.stdout
    if fault == "missing revision":
        assert "no migration revision" in result.stderr
    if fault == "restore":
        assert "already exists" in result.stderr
        assert (state / "restore_attempts").read_text() == "1"
    _assert_clean(state)


def test_restore_connection_retries_are_bounded(deployment):
    run, state, _ = deployment
    result = run("restore-smoke.sh", _checkpoint(run), CONNECTION_FAILURES="1000")
    assert result.returncode != 0
    assert 1 < int((state / "restore_attempts").read_text()) <= 10
    assert "Connection refused" in result.stderr
    _assert_clean(state)


@pytest.mark.parametrize(
    "options",
    [
        {"DIRTY": "M file"},
        {"UPSTREAM": "c" * 40},
        {"FAULT": "restore"},
        {"FAULT": "label"},
        {"COMPOSE_PROJECT_NAME": "other"},
    ],
)
def test_unverified_release_never_switches_the_live_image(deployment, options):
    run, state, _ = deployment
    result = run("release.sh", **options)
    assert result.returncode != 0
    assert not (state / "deployments").exists()
    assert (state / "image").read_text() == OLD_IMAGE
    _assert_clean(state)


@pytest.mark.parametrize("fault", ["git-status", "git-archive"])
def test_failed_git_verification_keeps_the_live_image_and_allows_a_retry(deployment, fault):
    run, state, _ = deployment
    failed = run("release.sh", FAULT=fault)
    assert failed.returncode != 0
    assert not (state / "deployments").exists()
    assert (state / "image").read_text() == OLD_IMAGE
    _assert_clean(state)

    retried = run("release.sh", TEST_TIMESTAMP="20260407120001")
    assert retried.returncode == 0, retried.stderr
    assert (state / "image").read_text() == NEW_IMAGE
    _assert_clean(state)


@pytest.mark.parametrize("fault", ["probe", "public", "local", "revision", "container", "secret"])
def test_failed_release_serves_the_old_image_and_can_be_retried(deployment, fault):
    run, state, _ = deployment
    failed = run("release.sh", FAULT=fault)
    assert failed.returncode != 0
    assert (state / "deployments").read_text().splitlines() == [NEW_IMAGE, OLD_IMAGE]
    assert (state / "image").read_text() == OLD_IMAGE
    _assert_clean(state)
    retried = run("release.sh", TEST_TIMESTAMP="20260407120001")
    assert retried.returncode == 0, retried.stderr
    assert (state / "image").read_text() == NEW_IMAGE
    _assert_clean(state)


def test_unhealthy_rollback_points_to_the_recovery_backup(deployment):
    run, state, _ = deployment
    failed = run("release.sh", FAULT="rollback")
    assert failed.returncode != 0
    assert (state / "image").read_text() == OLD_IMAGE
    assert "healthy again" not in failed.stderr
    checkpoint = next(
        line.removeprefix("BACKUP_DIR=")
        for line in failed.stdout.splitlines()
        if line.startswith("BACKUP_DIR=")
    )
    assert checkpoint in failed.stderr
    assert Path(checkpoint).is_dir()
    _assert_clean(state)
    recovered = run("restore-smoke.sh", checkpoint)
    assert recovered.returncode == 0, recovered.stderr
    _assert_clean(state)
