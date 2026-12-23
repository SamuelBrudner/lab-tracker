"""A missing PostgreSQL marker must fail collection before CI filters tests."""

import os
import subprocess
import sys

import pytest

from tests.support.paths import REPO_ROOT


@pytest.mark.slow
def test_unmarked_indirect_database_user_fails_even_when_filtered_out(tmp_path):
    example = tmp_path / "test_selection.py"
    example.write_text(
        """import pytest

@pytest.fixture
def authenticated(postgres_client):
    return postgres_client

def test_database_write(authenticated):
    pass

def test_smoke():
    pass
""",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTEST_ADDOPTS": "-k smoke",
        "PYTHONPATH": os.pathsep.join((str(REPO_ROOT), str(REPO_ROOT / "src"))),
    }

    def collect():
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "tests.conftest",
                "--collect-only",
                "-q",
                "-o",
                "addopts=",
                str(example),
            ],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

    rejected = collect()
    assert rejected.returncode != 0
    assert "test_database_write" in rejected.stderr
    assert "@pytest.mark.postgres" in rejected.stderr

    example.write_text(
        example.read_text(encoding="utf-8").replace(
            "def test_database_write", "@pytest.mark.postgres\ndef test_database_write"
        ),
        encoding="utf-8",
    )
    accepted = collect()
    assert accepted.returncode == 0, accepted.stderr
    assert "test_smoke" in accepted.stdout
