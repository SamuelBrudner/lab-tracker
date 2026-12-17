"""Behavioural tests for the auth guard in scripts/serve-lan.sh (and serve-lan.ps1)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from lab_tracker.cli import serve_app
from tests.support.paths import REPO_ROOT

SHELL_SCRIPT = REPO_ROOT / "scripts" / "serve-lan.sh"
POWERSHELL_SCRIPT = REPO_ROOT / "scripts" / "serve-lan.ps1"

# Forward to the real interpreter, except for the migration/server launch,
# which only records that the guard let the script through.
FAKE_PYTHON = f"""#!/bin/sh
case "$1 $2" in
  "-m alembic") echo "FAKE-ALEMBIC $*"; exit 0 ;;
  "-m uvicorn") echo "FAKE-UVICORN $*"; exit 0 ;;
esac
exec "{sys.executable}" "$@"
"""


def _run(tmp_path: Path, *args: str, **env_overrides: str) -> subprocess.CompletedProcess[str]:
    tree = tmp_path / "tree"
    (tree / "scripts").mkdir(parents=True)
    shutil.copy2(SHELL_SCRIPT, tree / "scripts" / "serve-lan.sh")
    (tree / "src").symlink_to(REPO_ROOT / "src", target_is_directory=True)
    fake_python = tmp_path / "python"
    fake_python.write_text(FAKE_PYTHON, encoding="utf-8")
    fake_python.chmod(fake_python.stat().st_mode | stat.S_IXUSR)
    env = {key: value for key, value in os.environ.items() if not key.startswith("LAB_TRACKER_")}
    env.update(
        {
            "PYTHON_BIN": str(fake_python),
            "LAB_TRACKER_ENVIRONMENT": "local",
            "LAB_TRACKER_AUTH_ENABLED": "false",
            "LAB_TRACKER_DATABASE_URL": f"sqlite:///{tmp_path / 'lab.db'}",
        }
    )
    env.update(env_overrides)
    return subprocess.run(
        ["sh", str(tree / "scripts" / "serve-lan.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _serve(host, listeners, **options):
    def run_server(app, *, host, port, **kwargs):
        listeners.append((host, port))

    serve_app(
        host=host,
        port=8786,
        open_browser=False,
        run_migrations=False,
        server_runner=run_server,
        **options,
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell script")
@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "10.0.0.5", "192.168.1.20", "fd00::5", "lab-box.local"]
)
def test_both_launchers_refuse_non_loopback_when_auth_is_disabled(
    tmp_path: Path, host: str, monkeypatch
) -> None:
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", "local")
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "false")
    listeners = []
    with pytest.raises(SystemExit, match="Refusing to bind"):
        _serve(host, listeners)
    assert not listeners
    result = _run(tmp_path, "--host", host)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"Refusing to bind Lab Tracker to {host} while authentication is disabled" in (
        result.stderr
    )
    assert "FAKE-ALEMBIC" not in result.stdout
    assert "FAKE-UVICORN" not in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell script")
def test_default_host_is_refused_when_auth_is_disabled(tmp_path: Path) -> None:
    result = _run(tmp_path)

    assert result.returncode == 1
    assert "Refusing to bind Lab Tracker to 0.0.0.0" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell script")
@pytest.mark.parametrize(
    ("host", "override"),
    [
        ("127.0.0.1", False),
        ("localhost", False),
        ("::1", False),
        ("127.0.0.2", False),
        ("10.0.0.5", True),
        ("fd00::5", True),
    ],
)
def test_both_launchers_start_and_links_match_the_listener(tmp_path, host, override, monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", "local")
    monkeypatch.setenv("LAB_TRACKER_AUTH_ENABLED", "false")
    listeners = []
    _serve(host, listeners, insecure_allow_lan=override)
    assert listeners == [(host, 8786)]
    flags = ["--allow-insecure-auth-disabled"] if override else []
    result = _run(tmp_path, "--host", host, "--port", "8786", *flags)

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    [command] = [line.split() for line in lines if line.startswith("FAKE-UVICORN ")]
    assert command[command.index("--host") + 1] == host
    assert command[command.index("--port") + 1] == "8786"
    urls = [urlsplit(word) for word in result.stdout.split() if word.startswith("http://")]
    assert {(url.hostname, url.port, url.path) for url in urls} == {
        (host, 8786, "/app"),
        (host, 8786, "/app/capture"),
    }
    assert ("Phone capture" in result.stdout) is override


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows network cmdlets")
@pytest.mark.parametrize("allow", [False, True])
def test_powershell_requires_consent_for_unauthenticated_lan(tmp_path, allow):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    assert shell
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    launcher = shutil.copy2(POWERSHELL_SCRIPT, scripts)
    # Exercise real settings and the guard without opening a public listener.
    (tmp_path / "uvicorn.py").write_text(
        'import sys\nif __name__ == "__main__": print("LISTEN", *sys.argv[1:])\n'
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("LAB_TRACKER_")}
    env.update(
        PYTHONPATH=str(REPO_ROOT / "src"),
        LAB_TRACKER_ENVIRONMENT="local",
        LAB_TRACKER_AUTH_ENABLED="false",
        LAB_TRACKER_ALLOW_INSECURE_AUTH_DISABLED="0",
    )
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            launcher,
            "-Python",
            sys.executable,
            "-SkipMigrations",
            "-Port",
            "8786",
            *(["-AllowInsecureAuthDisabled"] if allow else []),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if not allow:
        assert result.returncode != 0
        assert "Refusing to bind" in result.stderr
        assert "LISTEN" not in result.stdout
        return
    assert result.returncode == 0, result.stderr
    [command] = [line.split() for line in result.stdout.splitlines() if line.startswith("LISTEN")]
    assert command[command.index("--host") + 1] == "0.0.0.0"
    assert command[command.index("--port") + 1] == "8786"
