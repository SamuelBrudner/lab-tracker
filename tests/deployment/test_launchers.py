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
        [str(launchers / "Start Lab Tracker.command")],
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


@pytest.mark.skipif(os.name == "nt", reason="macOS shell launcher")
@pytest.mark.parametrize("with_uv", [False, True], ids=["local-python", "uv"])
def test_launcher_finds_the_checkout_environment_without_a_global_install(tmp_path, with_uv):
    root, launchers = _checkout(tmp_path)
    (tmp_path / "dirname").symlink_to(shutil.which("dirname"))
    venv.EnvBuilder(with_pip=False, symlinks=True).create(root / ".venv")
    tools = root / ".venv" / "bin"
    # The test checkout has a local CLI but no running Lab Tracker server.
    # Each case provides exactly one usable entry point.
    command = "local_cli.py" if with_uv else "lab_tracker.py"
    (root / command).write_text(
        'import os, sys\nprint(os.getcwd())\nprint(sys.argv[1:])\nsys.exit(23)\n',
        encoding="utf-8",
    )
    if with_uv:
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("requires uv")
        (tmp_path / "uv").symlink_to(uv)
        target = tools / "lab-tracker"
        target.write_text('#!/bin/sh\nexec .venv/bin/python local_cli.py "$@"\n')
        target.chmod(0o700)

    result = subprocess.run(
        [str(launchers / "Start Lab Tracker.command")],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "HOME": str(tmp_path), "UV_OFFLINE": "1"},
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 23, result.stderr
    assert result.stdout.splitlines() == [str(root.resolve()), "['serve']"]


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
        command = [str(launchers / "Start Lab Tracker.command")]

    result = subprocess.run(
        command, cwd=tmp_path, env=env, text=True, input="\n", timeout=15, capture_output=True
    )
    assert "started locally" in result.stdout, result.stderr
    assert result.returncode == status
    if os.name == "nt" and status:
        assert str(status) in result.stdout and "uv" in result.stdout
