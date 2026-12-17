"""Run the image entrypoint without a container, using a local migration command."""

import os
import subprocess
import sys

import pytest

from tests.support.paths import REPO_ROOT

ENTRYPOINT = REPO_ROOT / "deploy" / "docker-entrypoint.sh"


@pytest.mark.skipif(os.name == "nt", reason="POSIX image entrypoint")
@pytest.mark.parametrize(("failures", "starts"), [(0, True), (2, True), (3, False)])
def test_entrypoint_starts_only_after_a_successful_migration(tmp_path, failures, starts):
    (tmp_path / "python").symlink_to(sys.executable)
    migrate = tmp_path / "alembic"
    migrate.write_text(
        """#!/bin/sh
[ "$*" = "upgrade head" ] || exit 2
echo attempt >> attempts
[ "$(wc -l < attempts)" -gt "$FAILURES" ]
""",
        encoding="utf-8",
    )
    migrate.chmod(0o700)
    runtime = tmp_path / "runtime"
    result = subprocess.run(
        ["sh", str(ENTRYPOINT), "touch", "started"],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "FAILURES": str(failures),
            "LAB_TRACKER_RUNTIME_ENV_DIR": str(runtime),
            "MIGRATION_SLEEP_SECONDS": "0",
        },
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert (result.returncode == 0) == starts, result.stderr
    assert (tmp_path / "started").exists() == starts
    assert len((tmp_path / "attempts").read_text().splitlines()) == min(failures + 1, 3)
    if not starts:
        assert "migration failed" in result.stderr.lower()
    for name in ("auth-secret-key", "bootstrap-admin-token"):
        secret = (runtime / name).read_text().strip()
        assert secret and secret not in result.stdout + result.stderr
