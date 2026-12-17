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
PACKAGE_ROOT = MATLAB_ROOT / "+labtracker"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_matlab_package_files_exist() -> None:
    expected = {
        "+labtracker/Client.m",
        "+labtracker/fromEnv.m",
        "+labtracker/savefig.m",
        "+labtracker/uploadFigure.m",
        "+labtracker/+internal/sha256File.m",
        "+labtracker/+internal/fileUri.m",
        "+labtracker/+internal/figureMetadata.m",
        "+labtracker/+internal/queueOffline.m",
        "+labtracker/+internal/activeSession.m",
        "+labtracker/+internal/captureProject.m",
        "+labtracker/+internal/runMetadata.m",
        "examples/capture_figure_smoke.m",
    }

    assert expected <= {
        path.relative_to(MATLAB_ROOT).as_posix() for path in MATLAB_ROOT.rglob("*.m")
    }


def test_matlab_client_runs_without_a_python_bridge() -> None:
    combined = "\n".join(_read(path) for path in MATLAB_ROOT.rglob("*.m"))

    assert "py." not in combined
    assert "pyrun" not in combined
    assert "system('python" not in combined
    assert 'system("python' not in combined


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
    assert "without installing\nor calling Python" in matlab_doc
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


def test_matlab_capture_queues_offline_and_reads_the_checkout_context() -> None:
    """Parity with the Python capture core, checked as source contracts (the
    Octave run in test_matlab_offline_queue.py exercises it where available)."""

    internal = PACKAGE_ROOT / "+internal"
    upload = _read(PACKAGE_ROOT / "uploadFigure.m")
    for helper in (
        "captureProject",
        "activeSession",
        "captureMetadata",
        "sessionTarget",
        "isTransportFailure",
        "queueOffline",
        "circuitBreaker",
        "warnOnce",
    ):
        assert f"labtracker.internal.{helper}(" in upload
    queue = _read(internal / "queueOffline.m")
    for text in (
        "lab-tracker-matlab-figure",
        "staged-note",
        "LAB_TRACKER_CAPTURE_OUTBOX",
        "writeJsonAtomic",
        "watchOutboxPath",
    ):
        assert text in queue
    atomic = _read(internal / "writeJsonAtomic.m")
    assert ".tmp" in atomic and "movefile" in atomic
    assert "java.security.MessageDigest" in _read(internal / "sha256File.m")
    outbox = _read(internal / "watchOutboxPath.m")
    assert "LAB_TRACKER_WATCH_OUTBOX" in outbox
    session = _read(internal / "activeSession.m")
    for text in (
        "LAB_TRACKER_SESSION_ID",
        "LAB_TRACKER_SESSION_CONTEXT",
        "session.json",
        "expires_at",
    ):
        assert text in session
    assert "lt_ids.json" in _read(internal / "captureProject.m")
    run = _read(internal / "runMetadata.m")
    for key in (
        "run_captured_at",
        "run_git_commit",
        "run_git_commit_error",
        "run_git_dirty",
        "run_git_status_error",
        "run_repo_remote_url",
        "credentialFreeRemote",
    ):
        assert key in run
