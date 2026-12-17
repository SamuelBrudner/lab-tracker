"""Exercise the native launchers from outside a checkout with a local command."""

import os
import shutil
import subprocess
import venv

import pytest

from tests.support.paths import REPO_ROOT

LAUNCHERS = REPO_ROOT / "deploy" / "launchers"


def _checkout(tmp_path):
    root = tmp_path / "Lab Tracker"
    launchers = root / "deploy" / "launchers"
    shutil.copytree(LAUNCHERS, launchers)
    return root, launchers


@pytest.mark.skipif(os.name == "nt", reason="macOS shell launcher")
def test_missing_install_explains_how_to_start(tmp_path):
    _, launchers = _checkout(tmp_path)
    for tool in ("dirname", "cat"):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    result = subprocess.run(
        ["/bin/sh", str(launchers / "Start Lab Tracker.command")],
        cwd=tmp_path,
        env={"PATH": str(tmp_path)},
        text=True,
        input="\n",
        timeout=10,
        capture_output=True,
    )
    assert result.returncode != 0
    assert "install uv" in result.stdout.lower()
    assert "right-click" in result.stdout.lower()


@pytest.mark.parametrize("status", [0, 23])
def test_native_launcher_serves_from_checkout_and_reports_exit_status(tmp_path, status):
    root, launchers = _checkout(tmp_path)
    env = {**os.environ, "SERVE_STATUS": str(status)}
    if os.name == "nt":
        # A batch-file stub would take over cmd.exe and skip the launcher's exit path.
        # A native interpreter named lab-tracker.exe runs the local "serve" file.
        venv.EnvBuilder(with_pip=False).create(tmp_path / "tools")
        tools = tmp_path / "tools" / "Scripts"
        shutil.copyfile(tools / "python.exe", tools / "lab-tracker.exe")
        (root / "serve").write_text(
            'import os, sys\nprint("started locally")\nsys.exit(int(os.environ["SERVE_STATUS"]))',
            encoding="utf-8",
        )
        env["PATH"] = os.pathsep.join([str(tools), os.path.join(env["SYSTEMROOT"], "System32")])
        command = ["cmd.exe", "/d", "/c", str(launchers / "Start Lab Tracker.bat")]
    else:
        (tmp_path / "dirname").symlink_to(shutil.which("dirname"))
        target = tmp_path / "lab-tracker"
        target.write_text(
            '#!/bin/sh\n[ "$*" = serve ] && [ "$(pwd -P)" = "$CHECKOUT" ] || exit 2\n'
            'echo "started locally"\nexit "$SERVE_STATUS"\n',
            encoding="utf-8",
        )
        target.chmod(0o700)
        env.update(PATH=str(tmp_path), CHECKOUT=str(root.resolve()))
        command = ["/bin/sh", str(launchers / "Start Lab Tracker.command")]

    result = subprocess.run(
        command, cwd=tmp_path, env=env, text=True, input="\n", timeout=15, capture_output=True
    )
    assert "started locally" in result.stdout, result.stderr
    assert result.returncode == status
    if os.name == "nt" and status:
        assert str(status) in result.stdout and "uv" in result.stdout
