"""Tests for OS-scheduler enrollment, the applied-repos registry, doctor --all,
and the schedulable `lt watch run` composition."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from lab_tracker.cli import init_consumer_repo
from lab_tracker_client import cli as lt_cli
from lab_tracker_client.client import LTValidationError
from lab_tracker_client.registry import list_repos, record_repo, registry_path
from lab_tracker_client.schedule import (
    install_schedule,
    task_name,
    uninstall_schedule,
)
from tests.support.capture import cli_tracker, download_note
from tests.support.cron import assert_cron_interval


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "lt-home"))
    monkeypatch.setenv("LAB_TRACKER_SKILLS_HOME", str(tmp_path / "skills-home"))
    for name in (
        "LAB_TRACKER_BASE_URL",
        "LAB_TRACKER_ACCESS_TOKEN",
        "LAB_TRACKER_WATCH_CONFIG",
        "LAB_TRACKER_WATCH_OUTBOX",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


class _FakeRunner:
    """Captures scheduler invocations; never touches the real scheduler."""

    def __init__(self, crontab_text: str = "") -> None:
        self.calls: list[list[str]] = []
        self.crontab_text = crontab_text
        self.agents = {}
        self.refuse_next_load = False
        self.denied = None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.denied == argv[:2]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="permission denied")
        if argv[:2] == ["crontab", "-l"]:
            return subprocess.CompletedProcess(argv, 0, stdout=self.crontab_text, stderr="")
        if argv[:2] == ["crontab", "-"]:
            self.crontab_text = kwargs.get("input", "")
        if argv[:2] == ["launchctl", "load"]:
            if self.refuse_next_load:
                self.refuse_next_load = False
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="load refused")
            self.agents[argv[2]] = plistlib.loads(Path(argv[2]).read_bytes())
        if argv[:2] == ["launchctl", "unload"]:
            self.agents.pop(argv[2], None)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def _watch_config(tmp_path: Path) -> Path:
    config = tmp_path / "repo" / ".lab-tracker" / "watch.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"version": 1, "outbox": ".lab-tracker/outbox/watch", "watches": []}),
        encoding="utf-8",
    )
    return config


@pytest.fixture
def recording_lt(tmp_path):
    if os.name == "nt":
        pytest.skip("Cron and launchd argument recorder requires a POSIX shell")
    path = tmp_path / "lt recorder"
    path.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    path.chmod(0o700)
    return str(path)


def _run_cron_watches(runner):
    # Cron hands the command after the five time fields to the shell.
    return [
        subprocess.check_output(
            ["/bin/sh", "-c", line.split(None, 5)[5]], text=True, timeout=10
        ).splitlines()
        for line in runner.crontab_text.splitlines()
        if "# LAB-TRACKER-WATCH" in line
    ]


def test_each_scheduled_checkout_receives_its_literal_path(home, recording_lt):
    first = _watch_config(home / "Study A")
    second = _watch_config(home / "Budget $5 run")
    backup = "0 1 * * * /usr/bin/backup\n"
    runner = _FakeRunner(backup)
    for config in (first, second):
        install_schedule(config_path=config, lt_path=recording_lt, platform="linux", runner=runner)

    expected = [
        ["watch", "run", "--config", str(path.resolve()), "--fail-silent"]
        for path in (first, second)
    ]
    assert sorted(_run_cron_watches(runner)) == sorted(expected)
    uninstall_schedule(config_path=first, platform="linux", runner=runner)
    assert _run_cron_watches(runner) == [expected[1]]
    assert backup in runner.crontab_text


@pytest.mark.parametrize("lt_path", ["/bin/lt\nnew", "/bin/lt%new"])
def test_unrepresentable_cron_path_leaves_existing_jobs_alone(home, lt_path):
    runner = _FakeRunner("0 1 * * * /usr/bin/backup\n")
    with pytest.raises(LTValidationError, match="Cron paths"):
        install_schedule(
            config_path=_watch_config(home), lt_path=lt_path, platform="linux", runner=runner
        )
    assert runner.crontab_text == "0 1 * * * /usr/bin/backup\n"


def test_schedule_windows_uses_schtasks_with_deterministic_name(home) -> None:
    config = _watch_config(home)
    runner = _FakeRunner()
    payload = install_schedule(
        config_path=config,
        interval_minutes=10,
        lt_path="C:/venv/Scripts/lt.exe",
        platform="win32",
        runner=runner,
    )
    assert payload["scheduler"] == "schtasks"
    assert payload["task_name"] == task_name(config.resolve())
    argv = runner.calls[0]
    assert argv[:3] == ["schtasks", "/Create", "/F"]
    assert argv[argv.index("/MO") + 1] == "10"
    command = argv[argv.index("/TR") + 1]
    assert "watch run" in command
    assert "--fail-silent" in command
    assert str(config.resolve()) in command

    removal = uninstall_schedule(config_path=config, platform="win32", runner=runner)
    assert removal["action"] == "removed"
    assert runner.calls[-1][:3] == ["schtasks", "/Delete", "/F"]


def test_schedule_cron_upserts_managed_line(home) -> None:
    config = _watch_config(home)
    runner = _FakeRunner(crontab_text="0 1 * * * /usr/bin/backup\n")
    payload = install_schedule(
        config_path=config,
        interval_minutes=5,
        lt_path="/venv/bin/lt",
        platform="linux",
        runner=runner,
    )
    assert payload["scheduler"] == "crontab"
    assert_cron_interval(payload["cron_line"], 5)
    assert "# LAB-TRACKER-WATCH" in payload["cron_line"]
    assert "/usr/bin/backup" in runner.crontab_text
    assert payload["cron_line"] in runner.crontab_text

    # Re-install replaces the managed line instead of stacking duplicates.
    install_schedule(
        config_path=config,
        interval_minutes=12,
        lt_path="/venv/bin/lt",
        platform="linux",
        runner=runner,
    )
    [watch] = [line for line in runner.crontab_text.splitlines() if "# LAB-TRACKER-WATCH" in line]
    assert_cron_interval(watch, 12)

    uninstall_schedule(config_path=config, platform="linux", runner=runner)
    assert "# LAB-TRACKER-WATCH" not in runner.crontab_text
    assert "/usr/bin/backup" in runner.crontab_text


def test_schedule_refuses_to_clobber_unreadable_crontab(home) -> None:
    config = _watch_config(home)

    class _Failing(_FakeRunner):
        def __call__(self, argv, **kwargs):
            self.calls.append(list(argv))
            if argv[:2] == ["crontab", "-l"]:
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="permission denied"
                )
            return super().__call__(argv, **kwargs)

    runner = _Failing()
    # An AMBIGUOUS crontab read failure must refuse rather than risk
    # replacing the user's real crontab with only our line.
    with pytest.raises(Exception, match="refusing"):
        install_schedule(
            config_path=config, lt_path="/venv/bin/lt", platform="linux", runner=runner
        )
    assert ["crontab", "-"] not in [call[:2] for call in runner.calls]

    # A definite "no crontab for user" is a legitimate empty start.
    class _Empty(_FakeRunner):
        def __call__(self, argv, **kwargs):
            self.calls.append(list(argv))
            if argv[:2] == ["crontab", "-l"]:
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="no crontab for snb6"
                )
            return super().__call__(argv, **kwargs)

    empty_runner = _Empty()
    payload = install_schedule(
        config_path=config, lt_path="/venv/bin/lt", platform="linux", runner=empty_runner
    )
    assert payload["cron_line"] in empty_runner.crontab_text


def test_schedule_requires_existing_config_and_sane_interval(home) -> None:
    runner = _FakeRunner()
    with pytest.raises(Exception, match="lt watch add"):
        install_schedule(
            config_path=home / "missing" / "watch.json",
            platform="linux",
            runner=runner,
        )
    config = _watch_config(home)
    with pytest.raises(Exception, match="interval"):
        install_schedule(
            config_path=config, interval_minutes=0, platform="linux", runner=runner
        )
    assert runner.calls == []


def test_schedule_cli_requires_consent_and_dry_run_touches_nothing(
    home, monkeypatch, capsys
) -> None:
    config = _watch_config(home)
    monkeypatch.chdir(config.parent.parent)

    with pytest.raises(SystemExit, match="--yes"):
        lt_cli.main(["setup", "schedule"])

    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a))
    lt_cli.main(["setup", "schedule", "--dry-run", "--lt-path", "C:/x/lt.exe"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "setup-schedule"
    assert payload["action"] == "would-install"
    assert called == []
    assert list_repos() == []


def test_schedule_rejects_cron_incompatible_intervals(home) -> None:
    config = _watch_config(home)
    runner = _FakeRunner("0 7 * * * backup\n")
    install_schedule(config_path=config, lt_path="/bin/lt", platform="linux", runner=runner)
    before = runner.crontab_text
    for minutes in (7, 90, 1440):
        with pytest.raises(LTValidationError, match="divide an hour"):
            install_schedule(
                config_path=config,
                interval_minutes=minutes,
                lt_path="/bin/lt",
                platform="linux",
                runner=runner,
            )
        assert runner.crontab_text == before
    with pytest.raises(LTValidationError, match="1439"):
        install_schedule(config_path=config, interval_minutes=2000, platform="win32", runner=runner)


def test_schedule_cron_preserves_user_lines_verbatim(home) -> None:
    config = _watch_config(home)
    # Leading blank line and trailing blank line belong to the user.
    runner = _FakeRunner(crontab_text="\n0 1 * * * /usr/bin/backup\n\n")
    install_schedule(
        config_path=config, lt_path="/venv/bin/lt", platform="linux", runner=runner
    )
    lines = runner.crontab_text.splitlines()
    assert lines[0] == ""
    assert lines[1] == "0 1 * * * /usr/bin/backup"
    assert lines[2] == ""
    assert "# LAB-TRACKER-WATCH" in lines[3]


def test_schedule_uninstall_raises_on_denied_delete(home) -> None:
    config = _watch_config(home)

    class _Denied(_FakeRunner):
        def __call__(self, argv, **kwargs):
            self.calls.append(list(argv))
            if argv[:2] == ["schtasks", "/Delete"]:
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="ERROR: Access is denied."
                )
            return super().__call__(argv, **kwargs)

    with pytest.raises(Exception, match="Delete failed"):
        uninstall_schedule(config_path=config, platform="win32", runner=_Denied())

    class _NotFound(_FakeRunner):
        def __call__(self, argv, **kwargs):
            self.calls.append(list(argv))
            if argv[:2] == ["schtasks", "/Delete"]:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout="",
                    stderr="ERROR: The system cannot find the file specified.",
                )
            return super().__call__(argv, **kwargs)

    payload = uninstall_schedule(config_path=config, platform="win32", runner=_NotFound())
    assert payload["action"] == "absent"


def test_registry_root_honest_for_custom_config_locations(home) -> None:
    from lab_tracker_client.registry import repo_root_for_config

    canonical = home / "repo" / ".lab-tracker" / "watch.json"
    assert repo_root_for_config(canonical) == (home / "repo").resolve()
    custom = home / "configs" / "watch.json"
    assert repo_root_for_config(custom) == (home / "configs").resolve()


def test_registry_round_trip_and_fail_soft(home) -> None:
    record_repo(home / "repo-a", "watch-add")
    record_repo(home / "repo-a", "hooks-install")
    record_repo(home / "repo-b", "init")

    repos = list_repos()
    assert len(repos) == 2
    entry = next(item for item in repos if item["root"].endswith("repo-a"))
    assert entry["actions"] == ["watch-add", "hooks-install"]

    registry_path().write_text("{broken", encoding="utf-8")
    assert list_repos() == []
    record_repo(home / "repo-c", "init")
    assert [Path(item["root"]).name for item in list_repos()] == ["repo-c"]


def test_init_and_watch_add_record_repos(home, monkeypatch, capsys) -> None:
    repo = home / "consumer"
    init_consumer_repo(repo)
    roots = [item["root"] for item in list_repos()]
    assert str(repo.resolve()) in roots

    monkeypatch.chdir(repo)
    config_path = repo / ".lab-tracker" / "watch.json"
    lt_cli.main(["watch", "add", "results", "--config", str(config_path)])
    capsys.readouterr()
    entry = next(item for item in list_repos() if item["root"] == str(repo.resolve()))
    assert "watch-add" in entry["actions"]

    # Dry-run init must not record.
    before = len(list_repos())
    init_consumer_repo(home / "dry-repo", dry_run=True)
    assert len(list_repos()) == before


@pytest.mark.usefixtures("offline_server")
@pytest.mark.slow
def test_doctor_all_sweeps_registry(home, monkeypatch, capsys) -> None:
    clean = home / "clean-repo"
    init_consumer_repo(clean, yes=True)
    drifted = home / "drifted-repo"
    init_consumer_repo(drifted, yes=True)
    claude = drifted / "CLAUDE.md"
    claude.write_text(
        claude.read_text(encoding="utf-8").replace("first-line", "first-line (edited)"),
        encoding="utf-8",
    )
    missing = home / "gone-repo"
    record_repo(missing, "init")

    with pytest.raises(SystemExit):
        lt_cli.main(["doctor", "--all"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "doctor-all"
    by_root = {Path(item["root"]).name: item for item in payload["repos"]}
    assert by_root["clean-repo"]["drifted"] == []
    assert by_root["drifted-repo"]["drifted"] == ["CLAUDE.md"]
    assert "lt update" in by_root["drifted-repo"]["suggestion"]
    assert by_root["gone-repo"]["missing"] is True

    # --fail-silent swallows the drift exit code for hooks/schedulers.
    lt_cli.main(["doctor", "--all", "--fail-silent"])

    # --prune-missing drops the stale entry (explicitly consented via the
    # flag); remaining drift still exits nonzero.
    with pytest.raises(SystemExit):
        lt_cli.main(["doctor", "--all", "--prune-missing"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["pruned"] == [str(missing.resolve())]
    assert all(not item.get("missing") for item in payload["repos"])
    roots = [item["root"] for item in list_repos()]
    assert str(missing.resolve()) not in roots


@pytest.mark.usefixtures("offline_server")
def test_doctor_all_names_markers_lt_update_cannot_fix(home, capsys) -> None:
    from lab_tracker.decision_context_constants import (
        CLAUDE_BLOCK_BEGIN,
        CLAUDE_BLOCK_END,
        CODE_CONVENTIONS_BLOCK_BEGIN,
        CODE_CONVENTIONS_BLOCK_END,
    )

    repo = home / "misordered-repo"
    init_consumer_repo(repo, yes=True)
    claude = repo / "CLAUDE.md"
    claude.write_text(
        f"# Mine\n{CODE_CONVENTIONS_BLOCK_END}\nx\n{CODE_CONVENTIONS_BLOCK_BEGIN}\n",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit):
        lt_cli.main(["doctor", "--all"])
    payload = json.loads(capsys.readouterr().out)

    [entry] = [item for item in payload["repos"] if Path(item["root"]).name == repo.name]
    [error] = entry["errors"]
    assert error["name"] == "CLAUDE.md"
    assert str(claude) in error["error"] and "comes before" in error["error"]
    # `lt update` refuses this file, so the advice is the manual fix.
    assert "by hand" in entry["suggestion"] and "CLAUDE.md" in entry["suggestion"]
    assert "refreshes them" not in entry["suggestion"]

    # A refused activation block alone, with every conventions block in
    # sync, still fails the sweep.
    claude.unlink()
    init_consumer_repo(repo, yes=True)
    claude.write_text(
        claude.read_text(encoding="utf-8")
        .replace(CLAUDE_BLOCK_BEGIN, "<!-- swap -->")
        .replace(CLAUDE_BLOCK_END, CLAUDE_BLOCK_BEGIN)
        .replace("<!-- swap -->", CLAUDE_BLOCK_END),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as sweep:
        lt_cli.main(["doctor", "--all"])
    payload = json.loads(capsys.readouterr().out)
    [entry] = [item for item in payload["repos"] if Path(item["root"]).name == repo.name]
    assert sweep.value.code == 1
    assert entry["drifted"] == [] and entry["errors"][0]["name"] == "CLAUDE.md"


def test_watch_run_delivers_only_included_files_and_drains_the_repo_queue(
    home, monkeypatch, capsys, client, admin_auth_headers
) -> None:
    repo = home / "run-repo"
    inbox = repo / "inbox"
    inbox.mkdir(parents=True)
    selected = inbox / "note.md"
    selected.write_bytes(b"scheduled capture")
    (inbox / "private.csv").write_bytes(b"excluded")
    config = str(repo / ".lab-tracker" / "watch.json")
    monkeypatch.chdir(repo)
    for adapter in ("REPO", "HPC"):
        monkeypatch.delenv(f"LAB_TRACKER_{adapter}_CONFIG", raising=False)
        monkeypatch.delenv(f"LAB_TRACKER_{adapter}_OUTBOX", raising=False)

    with cli_tracker(client, admin_auth_headers, monkeypatch) as tracker:
        project = tracker.get_or_create_project(name="Scheduled import").id
        lt_cli.main(["repo", "init", "--project", project])
        lt_cli.main(["repo", "report", "--summary", "Pending repo update", "--no-sync"])
        lt_cli.main(
            [
                "watch",
                "add",
                str(inbox),
                "--include",
                "*.md",
                "--project",
                project,
                "--config",
                config,
            ]
        )
        capsys.readouterr()
        lt_cli.main(["watch", "run", "--config", config])
        payload = json.loads(capsys.readouterr().out)
        notes = tracker.list_notes(project_id=project)

    assert payload["command"] == "watch-run"
    assert payload["errors"] == []
    assert payload["scan"]["configured"] is True
    [upload] = payload["sync"]["results"]
    drained = payload["outbox_sync"]
    assert drained["command"] == "outbox-sync"
    assert drained["errors"] == []
    adapters = {item["adapter"]: item for item in drained["adapters"]}
    [report] = adapters["repo"]["results"]
    assert report["action"] == "imported"
    assert adapters["hpc"]["skipped"] == "absent"
    assert not (repo / ".lab-tracker" / "outbox" / "hpc").exists()

    assert len(notes) == 2
    saved = {note.id: download_note(client, admin_auth_headers, note) for note in notes}
    assert saved[upload["note_id"]] == selected.read_bytes()
    assert b"Pending repo update" in saved[report["note_id"]]


def test_schedule_macos_keeps_the_old_job_until_the_new_agent_runs(
    home, monkeypatch, recording_lt
) -> None:
    config = _watch_config(home / "Study A")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home / "mac-home"))
    backup = "0 1 * * * /usr/bin/backup\n"
    runner = _FakeRunner(backup)
    install_schedule(config_path=config, lt_path=recording_lt, platform="linux", runner=runner)
    expected = ["watch", "run", "--config", str(config.resolve()), "--fail-silent"]

    def install_agent(*, draft=True):
        return install_schedule(
            config_path=config,
            interval_minutes=30,
            lt_path=recording_lt,
            request_draft=draft,
            platform="darwin",
            runner=runner,
        )

    runner.refuse_next_load = True
    with pytest.raises(LTValidationError, match="load refused"):
        install_agent()
    assert not runner.agents
    assert _run_cron_watches(runner) == [expected]
    assert backup in runner.crontab_text

    payload = install_agent()
    assert runner.crontab_text == backup
    [agent] = runner.agents.values()
    assert agent["StartInterval"] == 1800
    args = subprocess.check_output(agent["ProgramArguments"], text=True, timeout=10)
    assert args.splitlines() == [*expected, "--request-draft"]

    # A later rejected update must leave the working agent in place, too.
    runner.refuse_next_load = True
    with pytest.raises(LTValidationError, match="load refused"):
        install_agent(draft=False)
    assert list(runner.agents.values()) == [agent]
    plist_path = Path(payload["plist_path"])
    assert plist_path.parent == home / "mac-home" / "Library" / "LaunchAgents"
    assert plistlib.loads(plist_path.read_bytes()) == agent

    removed = uninstall_schedule(config_path=config, platform="darwin", runner=runner)
    assert removed["action"] == "removed"
    assert not plist_path.exists()
    assert not runner.agents
    assert uninstall_schedule(config_path=config, platform="darwin", runner=runner)["action"] == (
        "absent"
    )


@pytest.mark.parametrize("operation", ["-l", "-"], ids=["read", "write"])
def test_denied_cron_migration_keeps_one_working_watch_and_can_be_retried(
    home, monkeypatch, recording_lt, operation
):
    config = _watch_config(home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home / "mac-home"))
    backup = "0 1 * * * /usr/bin/backup\n"
    runner = _FakeRunner(backup)

    def install(platform):
        return install_schedule(
            config_path=config, platform=platform, lt_path=recording_lt, runner=runner
        )

    install("linux")
    expected = ["watch", "run", "--config", str(config.resolve()), "--fail-silent"]
    runner.denied = ["crontab", operation]
    with pytest.raises(LTValidationError, match="permission denied"):
        install("darwin")
    assert not runner.agents
    assert _run_cron_watches(runner) == [expected]

    runner.denied = None
    install("darwin")
    assert runner.crontab_text == backup
    [agent] = runner.agents.values()
    args = subprocess.check_output(agent["ProgramArguments"], text=True, timeout=10)
    assert args.splitlines() == expected


def test_denied_macos_removal_keeps_the_working_agent_removable(home, monkeypatch, recording_lt):
    config = _watch_config(home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home / "mac-home"))
    runner = _FakeRunner()
    setup = dict(config_path=config, platform="darwin", runner=runner)
    plist = Path(install_schedule(**setup, lt_path=recording_lt)["plist_path"])
    runner.denied = ["launchctl", "unload"]
    with pytest.raises(LTValidationError, match="permission denied"):
        uninstall_schedule(**setup)
    [running] = runner.agents.values()
    assert plistlib.loads(plist.read_bytes()) == running
    assert (
        str(config.resolve())
        in subprocess.check_output(running["ProgramArguments"], text=True, timeout=10).splitlines()
    )

    runner.denied = None
    assert uninstall_schedule(**setup)["action"] == "removed"
    assert not runner.agents and not plist.exists()


def test_schedule_macos_refuses_intervals_beyond_a_day_and_tolerates_no_crontab(
    home, monkeypatch
) -> None:
    config = _watch_config(home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home / "mac-home"))

    class _NoCron(_FakeRunner):
        def __call__(self, argv, **kwargs):
            self.calls.append(list(argv))
            if argv[:2] == ["crontab", "-l"]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no crontab for user")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(Exception, match="1439"):
        install_schedule(
            config_path=config, interval_minutes=2000, lt_path="/venv/bin/lt", platform="darwin"
        )
    payload = install_schedule(
        config_path=config, lt_path="/venv/bin/lt", platform="darwin", runner=_NoCron()
    )
    assert payload["action"] == "installed"


def test_schedule_request_draft_rides_the_cron_line(home) -> None:
    config = _watch_config(home)
    runner = _FakeRunner()
    payload = install_schedule(
        config_path=config,
        interval_minutes=5,
        lt_path="/venv/bin/lt",
        request_draft=True,
        platform="linux",
        runner=runner,
    )
    assert payload["cron_line"].split(" # ")[0].endswith("--fail-silent --request-draft")
    assert "--request-draft" in runner.crontab_text
