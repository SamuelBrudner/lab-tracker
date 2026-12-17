"""OS-scheduler enrollment for recurring capture sync.

Registers a per-config scheduled job running ``lt watch run --fail-silent``
(scan + sync in one process), mirroring the daily-review installer pattern:
the recurrence lives in the OS scheduler (Task Scheduler on Windows, a
launchd agent on macOS, a managed crontab line elsewhere) — the Lab Tracker
server stays free of background machinery. All scheduler interaction goes
through an injectable ``runner`` so tests never touch the real scheduler.

``lt watch run`` is the one drain for a repository: after scanning the
configured watches and syncing the watch outbox it also drains the ``lt repo``
and ``lt hpc`` outboxes of the same repository. A single scheduled job
therefore empties every adapter queue; nothing here chains a second command
(schtasks ``/TR`` cannot chain without ``cmd /c`` quoting and is capped at
:data:`_SCHTASKS_COMMAND_LIMIT` characters, and a second task would double
the install/uninstall surface).
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from lab_tracker_client.client import LTValidationError

JsonObject = dict[str, Any]

DEFAULT_INTERVAL_MINUTES = 15
_TASK_NAME_PREFIX = "LabTrackerWatch"
_CRON_MARKER_PREFIX = "# LAB-TRACKER-WATCH"
_LAUNCHD_LABEL_PREFIX = "com.lab-tracker.watch"
# schtasks /TR rejects commands longer than 261 characters.
_SCHTASKS_COMMAND_LIMIT = 261

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def task_name(config_path: Path) -> str:
    # normcase so install/uninstall agree on Windows even when the config no
    # longer exists on disk (resolve() preserves typed case for missing paths).
    identity = os.path.normcase(str(config_path))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return f"{_TASK_NAME_PREFIX}-{digest}"


def watch_run_command(
    lt_path: str, config_path: Path, *, request_draft: bool = False, platform: str | None = None
) -> str:
    """The scheduled command: scan + watch sync + repo/hpc outbox drain, fail-silent."""

    argv = watch_run_argv(lt_path, config_path, request_draft=request_draft)
    target = platform or sys.platform
    if target == "win32":
        return subprocess.list2cmdline(argv)
    # Cron splits on newlines and treats % as a stdin delimiter before the
    # shell sees the command, even inside shell quotes.
    command = shlex.join(argv)
    if target != "darwin" and any(char in command for char in "\r\n%"):
        raise LTValidationError("Cron paths cannot contain a newline or a percent sign.")
    return command


def watch_run_argv(lt_path: str, config_path: Path, *, request_draft: bool = False) -> list[str]:
    argv = [lt_path, "watch", "run", "--config", str(config_path), "--fail-silent"]
    if request_draft:
        argv.append("--request-draft")
    return argv


def launchd_label(config_path: Path) -> str:
    return f"{_LAUNCHD_LABEL_PREFIX}.{task_name(config_path).rsplit('-', 1)[-1]}"


def launchd_plist_path(config_path: Path) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{launchd_label(config_path)}.plist"


def _launchd_plist(label: str, argv: list[str], interval_minutes: int) -> str:
    import plistlib

    payload = {
        "Label": label,
        "ProgramArguments": argv,
        "StartInterval": int(interval_minutes) * 60,
        "RunAtLoad": False,
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }
    return plistlib.dumps(payload, sort_keys=True).decode("utf-8")


def install_schedule(
    *,
    config_path: str | Path,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    lt_path: str | None = None,
    request_draft: bool = False,
    dry_run: bool = False,
    platform: str | None = None,
    runner: Runner | None = None,
) -> JsonObject:
    if interval_minutes < 1:
        raise LTValidationError("--interval-minutes must be 1 or greater.")
    resolved_platform = platform or sys.platform
    if resolved_platform in {"win32", "darwin"}:
        if interval_minutes > 1439:
            raise LTValidationError(
                "--interval-minutes must be 1439 or less for the OS scheduler."
            )
    elif interval_minutes > 59 or 60 % interval_minutes:
        # A minute step restarts at each hour, even when the previous gap is shorter.
        raise LTValidationError(
            "For cron, --interval-minutes must divide an hour evenly. "
            "Choose 1, 2, 3, 4, 5, 6, 10, 12, 15, 20 or 30 minutes."
        )
    resolved_config = Path(config_path).expanduser().resolve()
    if not resolved_config.exists():
        raise LTValidationError(
            f"Watch config not found: {resolved_config}. "
            "A watch folder is registered with 'lt watch add' first."
        )
    resolved_runner = runner or subprocess.run
    resolved_lt = lt_path or _default_lt_path()
    command = watch_run_command(
        resolved_lt, resolved_config, request_draft=request_draft, platform=resolved_platform
    )
    name = task_name(resolved_config)
    payload: JsonObject = {
        "command": "setup-schedule",
        "action": "would-install" if dry_run else "installed",
        "scheduler": _scheduler_name(resolved_platform),
        "task_name": name,
        "interval_minutes": interval_minutes,
        "config": str(resolved_config),
        "scheduled_command": command,
        "request_draft": request_draft,
        "dry_run": dry_run,
    }
    if resolved_platform == "darwin":
        label = launchd_label(resolved_config)
        plist_path = launchd_plist_path(resolved_config)
        payload["launchd_label"] = label
        payload["plist_path"] = str(plist_path)
        if dry_run:
            return payload
        plist = _launchd_plist(
            label,
            watch_run_argv(resolved_lt, resolved_config, request_draft=request_draft),
            interval_minutes,
        )
        # A denied read leaves us unable to rule out a second watch job.
        existing = _read_crontab(resolved_runner)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        previous = plist_path.read_bytes() if plist_path.exists() else None
        if previous is not None:
            _launchctl(resolved_runner, "unload", plist_path)
        loaded = False
        try:
            plist_path.write_text(plist, encoding="utf-8")
            _launchctl(resolved_runner, "load", plist_path)
            loaded = True
            # Retire the old job only once the new agent is running.
            _remove_cron_line(resolved_runner, name, existing)
        except (LTValidationError, OSError, subprocess.SubprocessError):
            if loaded:
                _launchctl(resolved_runner, "unload", plist_path)
            if previous is None:
                plist_path.unlink(missing_ok=True)
            else:
                plist_path.write_bytes(previous)
                _launchctl(resolved_runner, "load", plist_path)
            raise
        return payload
    if resolved_platform == "win32":
        if len(command) > _SCHTASKS_COMMAND_LIMIT:
            raise LTValidationError(
                "The scheduled command exceeds the Windows Task Scheduler "
                f"limit of {_SCHTASKS_COMMAND_LIMIT} characters; use shorter "
                "paths or pass --lt-path."
            )
        if dry_run:
            return payload
        completed = resolved_runner(  # noqa: S603 - fixed executable, no shell.
            [
                "schtasks",
                "/Create",
                "/F",
                "/SC",
                "MINUTE",
                "/MO",
                str(interval_minutes),
                "/TN",
                name,
                "/TR",
                command,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            raise LTValidationError(
                f"schtasks /Create failed: {(completed.stderr or completed.stdout).strip()}"
            )
        return payload
    cron_line = (
        f"*/{interval_minutes} * * * * {command} "
        f"{_CRON_MARKER_PREFIX} {name}"
    )
    payload["cron_line"] = cron_line
    if dry_run:
        return payload
    existing = _read_crontab(resolved_runner)
    kept = _other_cron_lines(existing, name)
    kept.append(cron_line)
    # Preserve the user's crontab lines verbatim — only our marked line is
    # managed; no whole-file strip.
    _write_crontab(resolved_runner, "\n".join(kept) + "\n")
    return payload


def uninstall_schedule(
    *,
    config_path: str | Path,
    dry_run: bool = False,
    platform: str | None = None,
    runner: Runner | None = None,
) -> JsonObject:
    resolved_config = Path(config_path).expanduser().resolve()
    resolved_platform = platform or sys.platform
    resolved_runner = runner or subprocess.run
    name = task_name(resolved_config)
    payload: JsonObject = {
        "command": "setup-schedule",
        "action": "would-remove" if dry_run else "removed",
        "scheduler": _scheduler_name(resolved_platform),
        "task_name": name,
        "config": str(resolved_config),
        "dry_run": dry_run,
    }
    if dry_run:
        return payload
    if resolved_platform == "darwin":
        plist_path = launchd_plist_path(resolved_config)
        payload["plist_path"] = str(plist_path)
        removed_cron = _remove_cron_line(resolved_runner, name, _read_crontab(resolved_runner))
        if not plist_path.exists():
            payload["action"] = "removed" if removed_cron else "absent"
            return payload
        _launchctl(resolved_runner, "unload", plist_path)
        plist_path.unlink()
        return payload
    if resolved_platform == "win32":
        completed = resolved_runner(  # noqa: S603 - fixed executable, no shell.
            ["schtasks", "/Delete", "/F", "/TN", name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            detail = ((completed.stderr or "") + (completed.stdout or "")).lower()
            if "cannot find" in detail or "does not exist" in detail:
                payload["action"] = "absent"
                return payload
            # Access-denied etc.: the task still exists and keeps firing —
            # reporting 'absent' would hide that forever.
            raise LTValidationError(
                "schtasks /Delete failed: "
                f"{(completed.stderr or completed.stdout).strip()}"
            )
        return payload
    if not _remove_cron_line(resolved_runner, name, _read_crontab(resolved_runner)):
        payload["action"] = "absent"
    return payload


def _scheduler_name(platform: str) -> str:
    if platform == "win32":
        return "schtasks"
    if platform == "darwin":
        return "launchd"
    return "crontab"


def _other_cron_lines(existing: str, name: str) -> list[str]:
    marker = f" {_CRON_MARKER_PREFIX} {name}"
    return [line for line in existing.splitlines() if not line.rstrip().endswith(marker)]


def _remove_cron_line(runner: Runner, name: str, existing: str) -> bool:
    """Drop only the marked job, returning whether the crontab changed."""

    kept = _other_cron_lines(existing, name)
    if len(kept) == len(existing.splitlines()):
        return False
    _write_crontab(runner, ("\n".join(kept) + "\n") if kept else "")
    return True


def _launchctl(runner: Runner, verb: str, plist_path: Path) -> None:
    completed = runner(  # noqa: S603 - fixed executable, no shell.
        ["launchctl", verb, str(plist_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise LTValidationError(
            f"launchctl {verb} failed: {(completed.stderr or completed.stdout).strip()}"
        )


def _read_crontab(runner: Runner) -> str:
    completed = runner(  # noqa: S603 - fixed executable, no shell.
        ["crontab", "-l"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode == 0:
        return completed.stdout
    # Only a definite "no crontab for this user" may be treated as empty:
    # writing back on any OTHER failure would replace the user's real
    # crontab with just our line.
    if "no crontab for " in (completed.stderr or "").lower():
        return ""
    raise LTValidationError(
        f"crontab -l failed: {(completed.stderr or completed.stdout).strip()!r}; "
        "refusing to rewrite the crontab from an unknown state."
    )


def _write_crontab(runner: Runner, content: str) -> None:
    completed = runner(  # noqa: S603 - fixed executable, no shell.
        ["crontab", "-"],
        input=content,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise LTValidationError(
            f"crontab update failed: {(completed.stderr or completed.stdout).strip()}"
        )


def _default_lt_path() -> str:
    sibling = Path(sys.executable).parent / ("lt.exe" if sys.platform == "win32" else "lt")
    if sibling.exists():
        return str(sibling)
    found = shutil.which("lt")
    if found:
        return found
    raise LTValidationError(
        "Could not locate the lt executable for the scheduled command; pass --lt-path."
    )
