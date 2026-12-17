"""Unit tests for the daily-review scheduler installer implementation.

Loaded via importlib (the module lives under scripts/ so cron/launchd can run it
with the system python3), mirroring test_analysis_graph_draft_script.py.
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.support.cron import assert_cron_interval
from tests.support.paths import REPO_ROOT

SCRIPT_PATH = REPO_ROOT / "scripts" / "scheduler_install.py"
CRON_INSTALLER = REPO_ROOT / "scripts" / "install-daily-review.sh"

# Credentials engineered to break shell interpolation / sourcing or inject JSON.
ADVERSARIAL_SECRETS = [
    "pass word",
    'quote"inside',
    "single'quote",
    "$(rm -rf ~)",
    "`whoami`",
    "line\nbreak",
    "back\\slash",
    "semi;colon && echo pwned",
    "brace}{",
]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("scheduler_install", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load()


class TestValidateInterval:
    def test_accepts_positive_int(self):
        assert mod.validate_interval("15") == 15
        assert mod.validate_interval(30) == 30

    @pytest.mark.parametrize(
        "bad", ["0", "-5", "abc", "", "15.5", str(mod.MAX_INTERVAL_MINUTES + 1)]
    )
    def test_rejects_invalid(self, bad):
        with pytest.raises(mod.SchedulerConfigError):
            mod.validate_interval(bad)


class TestValidateBaseUrl:
    def test_accepts_http_and_https_and_strips_trailing_slash(self):
        assert mod.validate_base_url("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"
        assert mod.validate_base_url("https://lab.example.org") == "https://lab.example.org"

    @pytest.mark.parametrize(
        "bad",
        ["", "ftp://host", "not a url", "javascript:alert(1)", "http://ho st", "//host"],
    )
    def test_rejects_invalid(self, bad):
        with pytest.raises(mod.SchedulerConfigError):
            mod.validate_base_url(bad)

    @pytest.mark.parametrize(
        "payload",
        [
            'http://a";touch${IFS}/tmp/proof;"',  # quote/`;` breakout, IFS dodges whitespace
            "http://host/%0Ainjected",  # cron treats % as a newline
            "http://host;rm -rf /",
            "http://host$(id)",
            "http://host`id`",
        ],
    )
    def test_rejects_shell_injection_payloads(self, payload):
        with pytest.raises(mod.SchedulerConfigError):
            mod.validate_base_url(payload)


class TestBuildCronLine:
    TAG = "# lab-tracker-daily-review"

    def test_builds_a_line_for_valid_inputs(self):
        line = mod.build_cron_line(
            interval="15",
            base_url="https://lab.example.org",
            trigger="/opt/lt/trigger.sh",
            secrets_file="/home/user/.config/lab-tracker/daily review.secrets.json",
            log="/home/user/daily review.log",  # spaces are fine (double-quoted)
            tag=self.TAG,
        )
        assert line.startswith("*/15 * * * * ")
        assert 'LAB_TRACKER_BASE_URL="https://lab.example.org"' in line
        assert (
            'LAB_TRACKER_SECRETS_FILE="/home/user/.config/lab-tracker/'
            'daily review.secrets.json"' in line
        )
        assert line.endswith(self.TAG)

    @pytest.mark.parametrize(
        "log",
        ['/t/x";id;"', "/t/x%0Aid", "/t/x`id`", "/t/x$(id)", "/t/x;id", "/t/x\nid"],
    )
    def test_rejects_unsafe_log_paths(self, log):
        with pytest.raises(mod.SchedulerConfigError):
            mod.build_cron_line(
                interval="15",
                base_url="http://127.0.0.1:8000",
                trigger="/opt/lt/trigger.sh",
                secrets_file="/home/user/.config/lab-tracker/daily-review.secrets.json",
                log=log,
                tag=self.TAG,
            )

    def test_rejects_unsafe_trigger_path(self):
        with pytest.raises(mod.SchedulerConfigError):
            mod.build_cron_line(
                interval="15",
                base_url="http://127.0.0.1:8000",
                trigger='/opt/lt/"; id; "',
                secrets_file="/home/user/.config/lab-tracker/daily-review.secrets.json",
                log="/t/lt.log",
                tag=self.TAG,
            )

    def test_rejects_unsafe_secrets_file_path(self):
        with pytest.raises(mod.SchedulerConfigError):
            mod.build_cron_line(
                interval="15",
                base_url="http://127.0.0.1:8000",
                trigger="/opt/lt/trigger.sh",
                secrets_file="/tmp/secrets$(touch /tmp/proof).json",
                log="/t/lt.log",
                tag=self.TAG,
            )


class TestMergeCrontab:
    TAG = "# lab-tracker-daily-review"
    LINE = "*/15 * * * * trigger # lab-tracker-daily-review"

    def test_populated_crontab_dedupes_tag_and_preserves_others(self):
        existing = "0 9 * * * other-job\n*/5 * * * * stale # lab-tracker-daily-review\n"
        merged = mod.merge_crontab(existing, 0, "", tag=self.TAG, line=self.LINE)
        assert "other-job" in merged
        assert merged.count("lab-tracker-daily-review") == 1
        assert merged.rstrip().endswith(self.LINE)

    def test_absent_crontab_signal_is_treated_as_empty(self):
        merged = mod.merge_crontab("", 1, "no crontab for alice", tag=self.TAG, line=self.LINE)
        assert merged == self.LINE + "\n"

    def test_unexpected_read_failure_fails_closed(self):
        # A permission/transient error must NOT overwrite the crontab.
        with pytest.raises(mod.CrontabReadError):
            mod.merge_crontab(
                "keep-this-job", 1, "crontab: permission denied", tag=self.TAG, line=self.LINE
            )

    def test_fail_closed_via_subprocess_emits_nothing(self):
        result = subprocess.run(
            [
                sys.executable, str(SCRIPT_PATH), "merge-crontab",
                "--exit-code", "1", "--stderr", "crontab: some other error",
                "--tag", self.TAG, "--line", self.LINE,
            ],
            input="EXISTING IMPORTANT JOB\n",
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert result.stdout == ""  # never prints a would-be-overwriting crontab
        assert "refusing to overwrite" in result.stderr


class TestRedactUrlCredentials:
    def test_masks_password(self):
        assert (
            mod.redact_url_credentials("postgresql+psycopg://user:s3cret@host:5432/db")
            == "postgresql+psycopg://user:***@host:5432/db"
        )

    def test_leaves_credential_free_url_untouched(self):
        assert mod.redact_url_credentials("sqlite:///lab.db") == "sqlite:///lab.db"
        assert mod.redact_url_credentials("http://127.0.0.1:8000") == "http://127.0.0.1:8000"

    def test_never_leaks_the_password_substring(self):
        redacted = mod.redact_url_credentials("postgres://admin:hunter2@db.example.org/lt")
        assert "hunter2" not in redacted
        assert "admin" in redacted  # username is not a secret

    @pytest.mark.parametrize(
        "url,secret",
        [
            ("postgresql+psycopg://lab:pa/ss@host:5432/db", "pa/ss"),  # '/' defeats urlsplit
            ("postgresql+psycopg://lab:pa?ss@host:5432/db", "pa?ss"),  # '?'
            ("postgresql+psycopg://lab:pa#ss@host:5432/db", "pa#ss"),  # '#'
            ("postgresql://host:5432/db?password=s3cr3t&sslmode=require", "s3cr3t"),  # query
            ("postgres://user:secret@host/db?token=secret", "secret"),  # reused in query
            ("postgresql://user:s3cret@[2001:db8::1]:5432/db", "s3cret"),  # IPv6 host
        ],
    )
    def test_masks_every_secret_shape(self, url, secret):
        redacted = mod.redact_url_credentials(url)
        assert "***" in redacted
        assert secret not in redacted

    def test_preserves_ipv6_host_brackets(self):
        redacted = mod.redact_url_credentials("postgresql://u:pw@[2001:db8::1]:5432/db")
        assert "[2001:db8::1]:5432" in redacted
        assert "pw" not in redacted.replace(":***@", "")


class TestLoginRequestBody:
    @pytest.mark.parametrize("secret", ADVERSARIAL_SECRETS)
    def test_adversarial_credentials_round_trip_as_valid_json(self, secret):
        body = mod.login_request_body("ad\"min", secret)
        parsed = json.loads(body)  # must be valid JSON, not injected/broken
        assert parsed == {"username": 'ad"min', "password": secret}


class TestLaunchdPlist:
    def test_plist_parses_and_does_not_source_or_embed_secrets(self):
        rendered = mod.render_launchd_plist(
            label="com.lab-tracker.daily-review",
            trigger="/opt/lt/trigger.sh",
            secrets_file="/home/alice/.config/lab-tracker/daily-review.secrets.json",
            base_url="https://lab.example.org/",
            interval_seconds=900,
            log="/home/alice/.lab-tracker.log",
        )
        document = plistlib.loads(rendered.encode("utf-8"))
        # Runs the trigger directly — never `sh -c '. env'` that would eval secrets.
        assert document["ProgramArguments"] == ["/opt/lt/trigger.sh"]
        assert document["StartInterval"] == 900
        # Only the secrets-file PATH and validated base URL ride in the plist,
        # never a secret value.
        assert document["EnvironmentVariables"] == {
            "LAB_TRACKER_SECRETS_FILE": "/home/alice/.config/lab-tracker/daily-review.secrets.json",
            "LAB_TRACKER_BASE_URL": "https://lab.example.org",
        }


class TestSecretsFile:
    @pytest.mark.parametrize("secret", ADVERSARIAL_SECRETS)
    def test_adversarial_secret_round_trips_without_evaluation(self, tmp_path, secret):
        path = str(tmp_path / "daily-review.secrets.json")
        mod.write_secrets_file(path, {"LAB_TRACKER_API_KEY": secret, "LAB_TRACKER_ADMIN_PASS": ""})
        # Stored as JSON, read back structurally — equal to input, never shell-eval'd.
        assert mod.read_secret(path, "LAB_TRACKER_API_KEY") == secret
        assert mod.read_secret(path, "LAB_TRACKER_ADMIN_PASS") == ""  # empty omitted -> ""
        with open(path, encoding="utf-8") as handle:
            assert json.load(handle) == {"LAB_TRACKER_API_KEY": secret}

    def test_secrets_file_is_private(self, tmp_path):
        path = str(tmp_path / "secrets.json")
        mod.write_secrets_file(path, {"LAB_TRACKER_API_KEY": "lpat_abc"})
        mode = stat.S_IMODE(Path(path).stat().st_mode)
        assert mode == 0o600

    def test_missing_secrets_file_reads_empty(self, tmp_path):
        assert mod.read_secret(str(tmp_path / "nope.json"), "LAB_TRACKER_API_KEY") == ""

    def test_refuses_to_follow_a_symlink(self, tmp_path):
        target = tmp_path / "victim"
        target.write_text("do not clobber")
        link = tmp_path / "daily-review.secrets.json"
        link.symlink_to(target)
        with pytest.raises(OSError):  # O_NOFOLLOW -> ELOOP
            mod.write_secrets_file(str(link), {"LAB_TRACKER_API_KEY": "lpat_abc"})
        # The symlink target was never truncated/overwritten.
        assert target.read_text() == "do not clobber"

    def test_empty_credentials_keep_an_existing_non_empty_secrets_file(self, tmp_path):
        # Re-running an installer from a shell without the credential exported
        # (e.g. to change the interval) must not wipe the persisted token.
        path = str(tmp_path / "daily-review.secrets.json")
        mod.write_secrets_file(path, {"LAB_TRACKER_API_KEY": "lpat_persisted"})
        written = mod.write_secrets_file(
            path,
            {
                "LAB_TRACKER_API_KEY": "",
                "LAB_TRACKER_ADMIN_USER": "",
                "LAB_TRACKER_ADMIN_PASS": "",
            },
        )
        assert written is False
        assert mod.read_secret(path, "LAB_TRACKER_API_KEY") == "lpat_persisted"
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600

    def test_kept_secrets_file_is_retightened_to_private_mode(self, tmp_path):
        # Keeping the persisted token must not also keep a loosened mode.
        path = tmp_path / "daily-review.secrets.json"
        mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": "lpat_persisted"})
        path.chmod(0o644)
        assert mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": ""}) is False
        assert mod.read_secret(str(path), "LAB_TRACKER_API_KEY") == "lpat_persisted"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_non_utf8_existing_secrets_file_fails_loudly_instead_of_overwriting(
        self, tmp_path
    ):
        path = tmp_path / "daily-review.secrets.json"
        path.write_bytes(b"\xff\xfe not utf-8")
        with pytest.raises(mod.SchedulerConfigError, match="not valid JSON"):
            mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": ""})
        assert path.read_bytes() == b"\xff\xfe not utf-8"

    def test_new_credentials_replace_an_existing_secrets_file(self, tmp_path):
        path = str(tmp_path / "daily-review.secrets.json")
        mod.write_secrets_file(path, {"LAB_TRACKER_API_KEY": "lpat_old"})
        written = mod.write_secrets_file(
            path,
            {
                "LAB_TRACKER_API_KEY": "",
                "LAB_TRACKER_ADMIN_USER": "admin",
                "LAB_TRACKER_ADMIN_PASS": "pw",
            },
        )
        assert written is True
        with open(path, encoding="utf-8") as handle:
            assert json.load(handle) == {
                "LAB_TRACKER_ADMIN_USER": "admin",
                "LAB_TRACKER_ADMIN_PASS": "pw",
            }

    def test_lone_admin_password_keeps_the_stored_admin_user(self, tmp_path):
        # Rotating only the password (only LAB_TRACKER_ADMIN_PASS exported) must
        # not drop the persisted username, or every later login would fail.
        path = str(tmp_path / "daily-review.secrets.json")
        mod.write_secrets_file(
            path, {"LAB_TRACKER_ADMIN_USER": "admin", "LAB_TRACKER_ADMIN_PASS": "old"}
        )
        written = mod.write_secrets_file(
            path,
            {
                "LAB_TRACKER_API_KEY": "",
                "LAB_TRACKER_ADMIN_USER": "",
                "LAB_TRACKER_ADMIN_PASS": "new",
            },
        )
        assert written is True
        with open(path, encoding="utf-8") as handle:
            assert json.load(handle) == {
                "LAB_TRACKER_ADMIN_USER": "admin",
                "LAB_TRACKER_ADMIN_PASS": "new",
            }
        assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600

    def test_lone_admin_user_keeps_the_stored_admin_password(self, tmp_path):
        path = str(tmp_path / "daily-review.secrets.json")
        mod.write_secrets_file(
            path, {"LAB_TRACKER_ADMIN_USER": "old-admin", "LAB_TRACKER_ADMIN_PASS": "pw"}
        )
        assert mod.write_secrets_file(path, {"LAB_TRACKER_ADMIN_USER": "admin"}) is True
        with open(path, encoding="utf-8") as handle:
            assert json.load(handle) == {
                "LAB_TRACKER_ADMIN_USER": "admin",
                "LAB_TRACKER_ADMIN_PASS": "pw",
            }

    @pytest.mark.parametrize(
        ("stored", "provided", "missing"),
        [
            (None, {"LAB_TRACKER_ADMIN_PASS": "pw"}, "LAB_TRACKER_ADMIN_USER"),
            (
                {"LAB_TRACKER_API_KEY": "lpat_old"},
                {"LAB_TRACKER_ADMIN_PASS": "pw"},
                "LAB_TRACKER_ADMIN_USER",
            ),
            (
                {"LAB_TRACKER_API_KEY": "lpat_old"},
                {"LAB_TRACKER_ADMIN_USER": "admin"},
                "LAB_TRACKER_ADMIN_PASS",
            ),
        ],
    )
    def test_lone_admin_half_without_a_stored_other_half_fails_loudly(
        self, tmp_path, stored, provided, missing
    ):
        path = tmp_path / "daily-review.secrets.json"
        if stored is not None:
            mod.write_secrets_file(str(path), stored)
        before = path.read_bytes() if path.exists() else None
        with pytest.raises(mod.SchedulerConfigError, match=missing):
            mod.write_secrets_file(str(path), provided)
        assert (path.read_bytes() if path.exists() else None) == before

    def test_lone_admin_half_refusal_says_to_unset_it_or_export_its_pair(self, tmp_path):
        path = tmp_path / "daily-review.secrets.json"
        with pytest.raises(mod.SchedulerConfigError) as excinfo:
            mod.write_secrets_file(str(path), {"LAB_TRACKER_ADMIN_PASS": "pw"})
        message = str(excinfo.value)
        assert "unset LAB_TRACKER_ADMIN_PASS" in message
        assert "export LAB_TRACKER_ADMIN_USER" in message
        assert "export both" not in message

    @pytest.mark.parametrize(
        ("stored", "stray"),
        [
            (None, {"LAB_TRACKER_ADMIN_PASS": "pw"}),
            (None, {"LAB_TRACKER_ADMIN_USER": "admin"}),
            ({"LAB_TRACKER_API_KEY": "lpat_old"}, {"LAB_TRACKER_ADMIN_PASS": "pw"}),
        ],
    )
    def test_api_key_with_a_stray_admin_half_is_persisted_without_the_half(
        self, tmp_path, stored, stray
    ):
        # The API key is a complete credential that takes precedence at run
        # time, so a stray admin half next to it is not a reason to refuse;
        # it is dropped rather than persisted as a login that cannot work.
        path = tmp_path / "daily-review.secrets.json"
        if stored is not None:
            mod.write_secrets_file(str(path), stored)

        assert mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": "lpat_new", **stray})

        assert json.loads(path.read_text()) == {"LAB_TRACKER_API_KEY": "lpat_new"}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_api_key_with_a_lone_admin_half_still_carries_a_stored_pair(self, tmp_path):
        path = tmp_path / "daily-review.secrets.json"
        mod.write_secrets_file(
            str(path), {"LAB_TRACKER_ADMIN_USER": "admin", "LAB_TRACKER_ADMIN_PASS": "old"}
        )

        mod.write_secrets_file(
            str(path), {"LAB_TRACKER_API_KEY": "lpat_new", "LAB_TRACKER_ADMIN_PASS": "new"}
        )

        assert json.loads(path.read_text()) == {
            "LAB_TRACKER_API_KEY": "lpat_new",
            "LAB_TRACKER_ADMIN_USER": "admin",
            "LAB_TRACKER_ADMIN_PASS": "new",
        }

    def test_write_secrets_subcommand_reports_a_stray_admin_half_next_to_an_api_key(
        self, tmp_path
    ):
        path = tmp_path / "daily-review.secrets.json"
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in {"LAB_TRACKER_API_KEY", "LAB_TRACKER_ADMIN_USER", "LAB_TRACKER_ADMIN_PASS"}
        }
        env["LAB_TRACKER_API_KEY"] = "lpat_s3cret"
        env["LAB_TRACKER_ADMIN_PASS"] = "stray-s3cret"
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "write-secrets", str(path)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert "ignoring LAB_TRACKER_ADMIN_PASS" in result.stderr
        assert "LAB_TRACKER_API_KEY takes precedence" in result.stderr
        assert "keeping the stored" not in result.stderr
        assert "s3cret" not in result.stderr
        assert json.loads(path.read_text()) == {"LAB_TRACKER_API_KEY": "lpat_s3cret"}

    def test_write_secrets_subcommand_reports_the_carried_over_admin_user(self, tmp_path):
        path = tmp_path / "daily-review.secrets.json"
        mod.write_secrets_file(
            str(path), {"LAB_TRACKER_ADMIN_USER": "admin", "LAB_TRACKER_ADMIN_PASS": "old"}
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in {"LAB_TRACKER_API_KEY", "LAB_TRACKER_ADMIN_USER", "LAB_TRACKER_ADMIN_PASS"}
        }
        env["LAB_TRACKER_ADMIN_PASS"] = "s3cret-rotated"
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "write-secrets", str(path)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert "LAB_TRACKER_ADMIN_USER" in result.stderr
        assert "s3cret-rotated" not in result.stderr
        assert json.loads(path.read_text()) == {
            "LAB_TRACKER_ADMIN_USER": "admin",
            "LAB_TRACKER_ADMIN_PASS": "s3cret-rotated",
        }

    def test_write_secrets_subcommand_refuses_a_lone_admin_half(self, tmp_path):
        path = tmp_path / "daily-review.secrets.json"
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in {"LAB_TRACKER_API_KEY", "LAB_TRACKER_ADMIN_USER", "LAB_TRACKER_ADMIN_PASS"}
        }
        env["LAB_TRACKER_ADMIN_PASS"] = "pw"
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "write-secrets", str(path)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 2
        assert "LAB_TRACKER_ADMIN_USER" in result.stderr
        assert not path.exists()

    def test_empty_credentials_without_existing_file_write_an_empty_file(self, tmp_path):
        path = tmp_path / "daily-review.secrets.json"
        assert mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": ""}) is True
        assert json.loads(path.read_text()) == {}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_unreadable_existing_secrets_file_fails_loudly_instead_of_overwriting(
        self, tmp_path
    ):
        path = tmp_path / "daily-review.secrets.json"
        path.write_text("{not json")
        with pytest.raises(mod.SchedulerConfigError, match="not valid JSON"):
            mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": ""})
        assert path.read_text() == "{not json"

    def test_write_secrets_subcommand_reports_kept_file_on_stderr(self, tmp_path):
        path = tmp_path / "daily-review.secrets.json"
        mod.write_secrets_file(str(path), {"LAB_TRACKER_API_KEY": "lpat_persisted"})
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in {"LAB_TRACKER_API_KEY", "LAB_TRACKER_ADMIN_USER", "LAB_TRACKER_ADMIN_PASS"}
        }
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "write-secrets", str(path)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert "keeping the existing credentials" in result.stderr
        assert str(path) in result.stderr
        assert json.loads(path.read_text()) == {"LAB_TRACKER_API_KEY": "lpat_persisted"}


def _job_credentials(installed):
    tokens = shlex.split(installed.read_text().split(maxsplit=5)[5])
    [path] = [
        value.split("=", 1)[1] for value in tokens if value.startswith("LAB_TRACKER_SECRETS_FILE=")
    ]
    return Path(path)


# Simulate the scheduled process with no inherited credentials and a local
# recorder in place of curl. Verify the actual destination and header.
def _trigger(tmp_path, cron_line):
    curl_args = tmp_path / "curl-args"
    curl_args.unlink(missing_ok=True)
    curl_stub = tmp_path / "bin/curl"
    curl_stub.write_text('#!/bin/sh\nprintf "<%s>\\n" "$@" > "$CURL_ARGS"\n')
    curl_stub.chmod(0o755)
    command = cron_line.split(maxsplit=5)[5]
    subprocess.run(
        ["sh", "-c", command],
        check=True,
        timeout=10,
        env={
            "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "CURL_ARGS": str(curl_args),
        },
    )
    return curl_args.read_text()


class TestCronInstallerAdapter:
    """End-to-end tests of install-daily-review.sh with a stub crontab on PATH."""

    def _run(
        self,
        tmp_path,
        crontab_script: str,
        *,
        extra_env: dict[str, str] | None = None,
        url="http://127.0.0.1:8000",
        interval=15,
    ):
        stub_dir = tmp_path / "bin"
        stub_dir.mkdir(exist_ok=True)
        crontab = stub_dir / "crontab"
        crontab.write_text(crontab_script)
        crontab.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "LAB_TRACKER_DAILY_REVIEW_LOG": str(tmp_path / "daily-review.log"),
        }
        for key in (
            "LAB_TRACKER_API_KEY",
            "LAB_TRACKER_ADMIN_USER",
            "LAB_TRACKER_ADMIN_PASS",
        ):
            env.pop(key, None)
        env.update(extra_env or {})
        return subprocess.run(
            ["sh", str(CRON_INSTALLER), str(interval), url],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_fail_closed_when_crontab_read_errors(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "crontab: permission denied" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )
        result = self._run(tmp_path, script)
        assert result.returncode != 0
        # The crontab was never overwritten despite the read error.
        assert not installed.exists()
        assert not list((tmp_path / ".config/lab-tracker").glob("*.json"))

    def test_no_existing_crontab_installs_just_the_line(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )
        result = self._run(tmp_path, script)
        assert result.returncode == 0, result.stderr
        content = installed.read_text()
        assert content.count("lab-tracker-daily-review") == 1

    def test_installed_crontab_ends_with_newline_like_debian_cron_requires(self, tmp_path):
        # Debian/Ubuntu cron (3.0pl1) aborts with "new crontab file is missing
        # newline before EOF, can't install." when the piped crontab lacks a
        # final newline. The stub mirrors that check instead of blindly `cat`.
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
            # $(...) strips a trailing newline, so a non-empty last byte means none.
            f'if [ -n "$(tail -c 1 "{installed}")" ]; then\n'
            '    echo "new crontab file is missing newline before EOF, can\'t install." >&2\n'
            "    exit 1\n"
            "fi\n"
        )
        result = self._run(tmp_path, script)
        assert result.returncode == 0, result.stderr
        content = installed.read_text()
        assert content.endswith("\n")
        assert content.count("lab-tracker-daily-review") == 1

    _CRONTAB = """#!/bin/sh
if [ "$1" = "-l" ]; then
    cat "$HOME/installed-crontab"
elif [ -f "$HOME/deny-write" ]; then
    exit 1
else
    cat > "$HOME/installed-crontab"
fi
"""

    def test_success_merges_dedupes_tag_and_preserves_other_jobs(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        other_jobs = (
            "\n0 9 * * * unrelated-job  \n"
            "0 7 * * * /local/backup # lab-tracker-daily-review-reports\n"
            "0 5 * * * /local/reminder # lab-tracker-daily-review reminder\n"
            "# 0 4 * * * disabled # lab-tracker-daily-review\n"
            "# lab-tracker-daily-review instructions\n"
        )
        installed.write_text(other_jobs + "*/5 * * * * stale # lab-tracker-daily-review\n")
        for interval in (12, 15):
            result = self._run(tmp_path, self._CRONTAB, interval=interval)
            assert result.returncode == 0, result.stderr
            saved = installed.read_text()
            assert saved.startswith(other_jobs)
            [job] = saved[len(other_jobs) :].splitlines()
            assert_cron_interval(job, interval)

    @pytest.mark.parametrize("interval", [7, 90, 1440])
    def test_unrepresentable_interval_preserves_the_previous_job(self, tmp_path, interval):
        installed = tmp_path / "installed-crontab"
        existing = "0 7 * * * /local/backup\n"
        installed.write_text(existing)
        result = self._run(tmp_path, self._CRONTAB, interval=interval)
        assert result.returncode != 0 and "interval" in result.stderr.lower()
        assert installed.read_text() == existing
        assert not list((tmp_path / ".config/lab-tracker").glob("*.json"))

    def test_failed_server_change_keeps_the_old_job_and_key_together(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        installed.touch()

        def install(name):
            return self._run(
                tmp_path,
                self._CRONTAB,
                url=f"https://{name}.invalid",
                extra_env={"LAB_TRACKER_API_KEY": f"dummy-{name}"},
            )

        def check(line, name):
            sent = _trigger(tmp_path, line)
            assert f"<https://{name}.invalid/batches/run-due>" in sent
            assert [part for part in sent.splitlines() if "Authorization" in part] == [
                f"<Authorization: Bearer dummy-{name}>"
            ]

        assert install("first").returncode == 0
        first = installed.read_text()
        check(first, "first")
        denied = tmp_path / "deny-write"
        denied.touch()
        assert install("next").returncode != 0
        check(installed.read_text(), "first")

        denied.unlink()
        assert install("next").returncode == 0
        check(installed.read_text(), "next")
        # Even a previous invocation already handed to the shell must stay scoped.
        check(first, "first")

    @pytest.mark.parametrize("server", ["first", "next"])
    def test_previously_saved_key_is_only_migrated_for_the_same_server(self, tmp_path, server):
        installed = tmp_path / "installed-crontab"
        legacy = tmp_path / ".config/lab-tracker/daily-review.secrets.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({"LAB_TRACKER_API_KEY": "dummy-first"}))
        installed.write_text(
            '*/15 * * * * LAB_TRACKER_BASE_URL="https://first.invalid" '
            f'LAB_TRACKER_SECRETS_FILE="{legacy}" trigger # lab-tracker-daily-review\n'
        )

        result = self._run(tmp_path, self._CRONTAB, url=f"https://{server}.invalid")
        assert result.returncode == 0, result.stderr
        sent = _trigger(tmp_path, installed.read_text())
        assert f"<https://{server}.invalid/batches/run-due>" in sent
        assert ("<Authorization: Bearer dummy-first>" in sent) == (server == "first")

    def test_rerun_without_exported_credentials_keeps_persisted_token(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )
        first = self._run(
            tmp_path, script, extra_env={"LAB_TRACKER_API_KEY": "lpat_persisted"}
        )
        assert first.returncode == 0, first.stderr
        secrets_file = _job_credentials(installed)
        assert json.loads(secrets_file.read_text()) == {"LAB_TRACKER_API_KEY": "lpat_persisted"}

        # Documented flow: re-run in a fresh shell just to change the interval.
        second = self._run(tmp_path, script)
        assert second.returncode == 0, second.stderr
        assert "keeping the existing credentials" in second.stderr
        assert json.loads(secrets_file.read_text()) == {"LAB_TRACKER_API_KEY": "lpat_persisted"}
        assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600
        assert installed.read_text().count("lab-tracker-daily-review") == 1

    def test_rerun_with_only_a_new_admin_password_keeps_the_stored_admin_user(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )
        first = self._run(
            tmp_path,
            script,
            extra_env={"LAB_TRACKER_ADMIN_USER": "admin", "LAB_TRACKER_ADMIN_PASS": "old"},
        )
        assert first.returncode == 0, first.stderr
        secrets_file = _job_credentials(installed)

        second = self._run(tmp_path, script, extra_env={"LAB_TRACKER_ADMIN_PASS": "rotated"})

        assert second.returncode == 0, second.stderr
        assert json.loads(secrets_file.read_text()) == {
            "LAB_TRACKER_ADMIN_USER": "admin",
            "LAB_TRACKER_ADMIN_PASS": "rotated",
        }
        assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600

    def test_api_key_with_a_stray_admin_half_installs(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )

        result = self._run(
            tmp_path,
            script,
            extra_env={"LAB_TRACKER_API_KEY": "lpat_key", "LAB_TRACKER_ADMIN_USER": "admin"},
        )

        assert result.returncode == 0, result.stderr
        assert installed.exists()
        secrets_file = _job_credentials(installed)
        assert json.loads(secrets_file.read_text()) == {"LAB_TRACKER_API_KEY": "lpat_key"}

    def test_lone_admin_password_without_stored_user_aborts_before_installing(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )

        result = self._run(tmp_path, script, extra_env={"LAB_TRACKER_ADMIN_PASS": "pw"})

        assert result.returncode != 0
        assert "LAB_TRACKER_ADMIN_USER" in result.stderr
        assert not installed.exists()
        assert not list((tmp_path / ".config/lab-tracker").glob("*.json"))

    def test_persists_adversarial_token_and_future_cron_run_uses_it(self, tmp_path):
        installed = tmp_path / "installed-crontab"
        crontab_script = (
            "#!/bin/sh\n"
            'if [ "$1" = "-l" ]; then echo "no crontab for tester" >&2; exit 1; fi\n'
            f'cat > "{installed}"\n'
        )
        proof = tmp_path / "credential-was-executed"
        secret = f'lpat_quoted "space" $(touch {proof})'

        result = self._run(
            tmp_path,
            crontab_script,
            extra_env={"LAB_TRACKER_API_KEY": secret},
        )
        assert result.returncode == 0, result.stderr
        assert not proof.exists()

        secrets_file = _job_credentials(installed)
        assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600
        assert json.loads(secrets_file.read_text()) == {"LAB_TRACKER_API_KEY": secret}

        cron_line = next(
            line
            for line in installed.read_text().splitlines()
            if "lab-tracker-daily-review" in line
        )
        assert f'LAB_TRACKER_SECRETS_FILE="{secrets_file}"' in cron_line
        assert secret not in cron_line

        assert f"<Authorization: Bearer {secret}>" in _trigger(tmp_path, cron_line)
        assert not proof.exists()
