from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from tests.support.paths import REPO_ROOT as ROOT

MATLAB_ROOT = ROOT / "matlab"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_matlab_public_package_and_example_are_shipped() -> None:
    for name in ("Client", "fromEnv", "savefig", "uploadFigure"):
        assert (MATLAB_ROOT / "+labtracker" / f"{name}.m").is_file()
    assert (MATLAB_ROOT / "examples/capture_figure_smoke.m").is_file()


@pytest.mark.slow
@pytest.mark.matlab
@pytest.mark.skipif(
    not shutil.which("matlab") or not shutil.which("sh"),
    reason="requires a licensed MATLAB runtime and a POSIX shell",
)
def test_matlab_figure_round_trip_through_disposable_server() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LAB_TRACKER_")}
    env["LAB_TRACKER_PYTHON"] = sys.executable
    result = subprocess.run(
        ["sh", str(ROOT / "scripts" / "matlab-smoke.sh")],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    def verified_id(kind):
        [value] = [
            line.split("=", 1)[1]
            for line in result.stdout.splitlines()
            if line.startswith(f"LAB_TRACKER_SMOKE_VERIFIED_{kind}_ID=")
        ]
        return UUID(value)

    assert verified_id("NOTE") != verified_id("POINTER")


def test_matlab_docs_are_linked_from_public_docs() -> None:
    readme = _read(ROOT / "README.md")
    retained_surface = _read(ROOT / "docs" / "retained-v1-surface.md")
    matlab_doc = _read(ROOT / "docs" / "lab-tracker-matlab.md")

    assert "docs/lab-tracker-matlab.md" in readme
    assert "labtracker.savefig" in retained_surface
    assert "without installing or calling Python" in " ".join(matlab_doc.split())
    assert "LAB_TRACKER_ACCESS_TOKEN" in matlab_doc
    assert "capture_figure_smoke.m" in matlab_doc
    assert "scripts/matlab-smoke.sh" in matlab_doc
    assert "result.action" in matlab_doc


def test_matlab_smoke_reports_a_skip_without_a_runtime(tmp_path) -> None:
    shell = shutil.which("sh")
    if not shell:
        pytest.skip("requires a POSIX shell")
    result = subprocess.run(
        [shell, str(ROOT / "scripts" / "matlab-smoke.sh")],
        env={**os.environ, "PATH": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "LAB_TRACKER_SMOKE_ACTION=skipped" in result.stdout.splitlines()
    assert "LAB_TRACKER_SMOKE_VERIFIED_NOTE_ID=" not in result.stdout
