"""Test the scheduler installer contract and run the trigger against a local API."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.support.paths import REPO_ROOT

SCRIPTS = REPO_ROOT / "scripts"
INSTALLER = SCRIPTS / "install-daily-review.ps1"
TRIGGER = SCRIPTS / "daily-review-run-due.ps1"
DOC = REPO_ROOT / "docs" / "scheduled-daily-review.md"

SECRET_KEYS = ("LAB_TRACKER_API_KEY", "LAB_TRACKER_ADMIN_USER", "LAB_TRACKER_ADMIN_PASS")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _powershell_env() -> dict[str, str]:
    # Let Windows PowerShell find its own built-in modules. The CI runner's
    # PowerShell 7 module path can otherwise break Set-Acl in powershell.exe.
    excluded = {*SECRET_KEYS, "PSMODULEPATH"}
    return {k: v for k, v in os.environ.items() if k.upper() not in excluded}


@pytest.fixture
def install_task(tmp_path):
    """Run the actual Windows installer without registering or removing a task."""
    if os.name != "nt":
        pytest.skip("requires the Windows task scheduler and file permissions")
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    assert shell
    sandbox = tmp_path / "local app data"
    task = tmp_path / "task.json"
    driver = tmp_path / "install.ps1"
    driver.write_text(
        r"""
$ErrorActionPreference = "Stop"
Import-Module ScheduledTasks
$testName = "LabTrackerTest-" + [Guid]::NewGuid().ToString()
function Unregister-ScheduledTask { param($TaskName, $Confirm, $ErrorAction) }
function Register-ScheduledTask {
    param($TaskName, $Action, $Trigger, $Settings, $Description)
    if ($TaskName -ne $testName) { throw "Unexpected task name" }
    @{ executable = $Action.Execute; arguments = $Action.Arguments } |
        ConvertTo-Json | Set-Content -LiteralPath $env:TEST_TASK -Encoding UTF8
}
if ($env:TEST_DENY_ACL -eq "1") {
    function Set-Acl { throw "Permissions unavailable" }
}
& $env:TEST_INSTALLER -BaseUrl $env:TEST_URL -TaskName $testName
$path = Join-Path $env:LOCALAPPDATA 'LabTracker\daily-review.secrets.json'
if (Test-Path -LiteralPath $path) {
    $acl = Get-Acl -LiteralPath $path
    $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $rules = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
    if (-not $acl.AreAccessRulesProtected -or $rules.Count -ne 1 -or
        $rules[0].IdentityReference -ne $sid -or $rules[0].AccessControlType -ne 'Allow' -or
        $rules[0].FileSystemRights -ne 'FullControl') {
        throw "The saved credentials are not private to the current user"
    }
}
""",
        encoding="utf-8",
    )

    def install(
        url="https://lab.example.org", *, success=True, deny_permissions=False, **credentials
    ):
        env = _powershell_env()
        env.update(
            LOCALAPPDATA=str(sandbox),
            TEST_INSTALLER=str(INSTALLER),
            TEST_DENY_ACL=str(int(deny_permissions)),
            TEST_TASK=str(task),
            TEST_URL=url,
            **credentials,
        )
        task.unlink(missing_ok=True)
        result = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(driver),
            ],
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        assert task.exists() == success
        if success:
            action = json.loads(task.read_text(encoding="utf-8-sig"))
            assert action["executable"].lower() == "powershell.exe"
            args = action["arguments"]
            assert f'-File "{TRIGGER}"' in args
            assert f'-SecretsFile "{sandbox / "LabTracker" / "daily-review.secrets.json"}"' in args
            assert f'-LogFile "{sandbox / "LabTracker" / "daily-review.log"}"' in args
            assert f'-BaseUrl "{url.rstrip("/")}"' in args
            for secret in credentials.values():
                assert secret not in args + result.stdout + result.stderr
        return result

    return install, sandbox / "LabTracker" / "daily-review.secrets.json"


@pytest.mark.windows
def test_reinstall_keeps_private_credentials_and_supports_password_rotation(install_task):
    install, path = install_task
    install(LAB_TRACKER_ADMIN_USER="first-reviewer", LAB_TRACKER_ADMIN_PASS="dummy-initial")
    original = path.read_bytes()
    # Simulate credentials inherited from an older installation with a shared ACL.
    subprocess.run(["icacls", str(path), "/inheritance:e"], check=True)
    install()
    assert path.read_bytes() == original
    install(LAB_TRACKER_ADMIN_PASS="dummy-rotation")
    assert json.loads(path.read_text()) == {
        "LAB_TRACKER_ADMIN_USER": "first-reviewer",
        "LAB_TRACKER_ADMIN_PASS": "dummy-rotation",
    }


@pytest.mark.windows
def test_partial_login_does_not_replace_a_complete_credential(install_task):
    install, path = install_task
    install(LAB_TRACKER_API_KEY="test-review-token", LAB_TRACKER_ADMIN_USER="stray-reviewer")
    assert json.loads(path.read_text()) == {"LAB_TRACKER_API_KEY": "test-review-token"}
    original = path.read_bytes()
    result = install(LAB_TRACKER_ADMIN_PASS="dummy-partial", success=False)
    assert "LAB_TRACKER_ADMIN_USER" in result.stderr
    assert path.read_bytes() == original


@pytest.mark.windows
@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8000", "https://lab.example.org", "https://lab.example.org/api"]
)
def test_installer_accepts_plain_urls_and_warns_if_remote(install_task, url):
    install, _ = install_task
    result = install(url)
    assert ("no credential" in result.stdout.lower()) == ("127.0.0.1" not in url)


@pytest.mark.windows
@pytest.mark.parametrize(
    "url",
    [
        'http://a" -ApiKey "x',
        "http://host`$(id)",
        "http://host;calc",
        "ftp://host",
        "http://host\n",
        "",
    ],
)
def test_invalid_url_never_registers_a_task(install_task, url):
    install, path = install_task
    install(url, success=False, LAB_TRACKER_API_KEY="dummy-token")
    assert not path.exists()


@pytest.mark.windows
def test_permission_failure_never_writes_a_token(install_task):
    install, path = install_task
    result = install(deny_permissions=True, success=False, LAB_TRACKER_API_KEY="dummy-token")
    assert "Permissions unavailable" in result.stderr
    assert not path.exists() or path.read_bytes() == b""


@pytest.mark.windows
def test_installer_leaves_a_redirected_credentials_directory_untouched(install_task, tmp_path):
    install, path = install_task
    target = tmp_path / "other"
    target.mkdir()
    path.parent.parent.mkdir()
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(path.parent), str(target)], check=True
    )
    result = install(success=False, LAB_TRACKER_API_KEY="dummy-token")
    assert "symbolic link or junction" in " ".join(result.stderr.split())
    assert list(target.iterdir()) == []


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows scheduled task")
@pytest.mark.parametrize("credential", ["key", "login"])
def test_trigger_reports_failure_then_success_to_the_scheduler(tmp_path, credential):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    assert shell, "PowerShell is required for the Windows daily review task"
    calls = []
    logins = []

    class DueHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path == "/auth/login":
                logins.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                body = b'{"data":{"access_token":"from-login"}}'
            else:
                calls.append((self.path, self.headers.get("Authorization")))
                self.send_response(503 if len(calls) == 1 else 200)
                body = b"{}"
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    secrets = tmp_path / "credentials.json"
    password = "test-$literal;(value)"
    credentials = {"LAB_TRACKER_ADMIN_USER": "reviewer", "LAB_TRACKER_ADMIN_PASS": password}
    if credential == "key":
        credentials["LAB_TRACKER_API_KEY"] = "local-review"
    secrets.write_text(json.dumps(credentials))
    log = tmp_path / "review.log"
    with HTTPServer(("127.0.0.1", 0), DueHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for attempt, success in enumerate((False, True), start=1):
                result = subprocess.run(
                    [
                        shell,
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(TRIGGER),
                        "-BaseUrl",
                        f"http://127.0.0.1:{server.server_port}",
                        "-LogFile",
                        str(log),
                        *(["-SecretsFile", str(secrets)] if credential == "key" else []),
                    ],
                    env=_powershell_env()
                    | {"LAB_TRACKER_SECRETS_FILE": str(secrets) if credential == "login" else ""},
                    text=True,
                    capture_output=True,
                    timeout=25,
                )
                assert (result.returncode == 0) == success, result.stderr
                lines = log.read_text().splitlines()
                assert len(lines) == attempt
                assert ("triggered" if success else "failed") in lines[-1]
                for secret in ("local-review", "from-login", password):
                    assert secret not in log.read_text()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    token = "local-review" if credential == "key" else "from-login"
    assert calls == [("/batches/run-due", "Bearer " + token)] * 2
    expected = [] if credential == "key" else [{"username": "reviewer", "password": password}] * 2
    assert logins == expected


def test_docs_describe_the_windows_credential_file() -> None:
    doc = _text(DOC)

    assert "%LOCALAPPDATA%\\LabTracker\\daily-review.secrets.json" in doc
    assert "%LOCALAPPDATA%\\LabTracker\\daily-review.log" in doc
    assert "takes precedence over the admin login at run time" in " ".join(doc.split())
    assert "unset the lone variable, or export its pair too" in " ".join(doc.split())
