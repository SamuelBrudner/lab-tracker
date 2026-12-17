from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lab_tracker.repo_bridge import analysis_fields_from_repo_note
from lab_tracker.repository_conventions import (
    REPOSITORY_CONVENTIONS_HASH_METADATA_KEY,
    REPOSITORY_CONVENTIONS_METADATA_KEY,
)
from lab_tracker_client import LTRecord
from lab_tracker_client import cli as lt_cli
from lab_tracker_client.client import LTValidationError
from lab_tracker_client.repo import (
    HOOK_BEGIN_MARKER,
    HOOK_END_MARKER,
    capture_commit,
    event_metadata,
    hook_managed_block,
    init_config,
    install_post_commit_hook,
    merge_hook_text,
    outbox_status,
)
from tests.support.capture import cli_tracker, download_note


def _clear_repo_env(monkeypatch) -> None:
    monkeypatch.delenv("LAB_TRACKER_REPO_CONFIG", raising=False)
    monkeypatch.delenv("LAB_TRACKER_REPO_OUTBOX", raising=False)
    monkeypatch.delenv("LAB_TRACKER_REPO_RUN_ID", raising=False)
    monkeypatch.delenv("LAB_TRACKER_CONTAINER_REF", raising=False)
    monkeypatch.delenv("LAB_TRACKER_REPO_HOOK_ENABLED", raising=False)
    monkeypatch.delenv("LAB_TRACKER_LT", raising=False)
    monkeypatch.delenv("LAB_TRACKER_GIT_MAX_DIFF_LINES", raising=False)
    monkeypatch.delenv("LAB_TRACKER_GIT_CONTEXT_LINES", raising=False)
    # `lt repo report` drains after each capture: point the client at a closed
    # local port so tests (and the hook subprocesses they spawn) fail fast and
    # never reach a real server or a developer's saved profile.
    monkeypatch.setenv("LAB_TRACKER_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.delenv("LAB_TRACKER_ACCESS_TOKEN", raising=False)


class _FakeSyncClient:
    def __init__(self) -> None:
        self.uploads: list[dict[str, object]] = []
        self.draft_requests: list[str] = []

    def build_evidence_note_index(self, *, project_id: str, cache_dir: object = None) -> dict:
        return {}

    def _upload_note_file_payload(self, **kwargs: object) -> LTRecord:
        self.uploads.append(kwargs)
        return LTRecord({"note_id": f"note-{len(self.uploads)}"})

    def create_analysis_graph_draft(self, note_id: str) -> LTRecord:
        self.draft_requests.append(note_id)
        return LTRecord({"change_set_id": "cs-1"})

    def close(self) -> None:
        pass


def _git(path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo_config(path) -> None:
    from lab_tracker_client.repo import init_config

    init_config(
        project_id="project-1",
        config_path=path / ".lab-tracker" / "repo.json",
    )


def _init_git_repo(path) -> str:
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "remote", "add", "origin", "https://example.com/org/repo.git")
    (path / ".gitignore").write_text(".lab-tracker/\n", encoding="utf-8")
    (path / "analysis.py").write_text("print('hi')\n", encoding="utf-8")
    _git(path, "add", ".gitignore", "analysis.py")
    _git(path, "commit", "-q", "-m", "initial analysis")
    return _git(path, "rev-parse", "HEAD")


def _commit_file(path, name: str, text: str, subject: str) -> str:
    (path / name).write_text(text, encoding="utf-8")
    _git(path, "add", name)
    _git(path, "commit", "-q", "-m", subject)
    return _git(path, "rev-parse", "HEAD")


def _merge_commit(path) -> str:
    _git(path, "checkout", "-q", "-b", "feature")
    _commit_file(path, "feature.py", "print('feature')\n", "feature work")
    _git(path, "checkout", "-q", "-")
    _commit_file(path, "main.py", "print('main')\n", "main work")
    _git(path, "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
    return _git(path, "rev-parse", "HEAD")


def test_repo_report_delivers_the_summary_for_the_captured_commit(
    tmp_path, monkeypatch, capsys, client, admin_auth_headers
) -> None:
    _clear_repo_env(monkeypatch)
    checkout = tmp_path / "analysis"
    checkout.mkdir()
    commit = _init_git_repo(checkout)
    monkeypatch.chdir(checkout)

    with cli_tracker(client, admin_auth_headers, monkeypatch) as tracker:
        project = tracker.get_or_create_project(name="Analysis code").id
        lt_cli.main(["repo", "init", "--project", project])
        capsys.readouterr()
        lt_cli.main(["repo", "report", "--summary", "Pinned analysis state.", "--no-sync"])
        report_payload = json.loads(capsys.readouterr().out)
        lt_cli.main(["repo", "status"])
        status_payload = json.loads(capsys.readouterr().out)
        assert tracker.list_notes(project_id=project) == []

        _commit_file(checkout, "analysis.py", "print('later')\n", "Later change")
        lt_cli.main(["repo", "sync"])
        [note] = tracker.list_notes(project_id=project)

    assert report_payload["command"] == "repo-report"
    assert report_payload["action"] == "captured"
    assert report_payload["git_commit"] == commit
    assert report_payload["git_dirty"] is False
    assert status_payload["command"] == "repo-status"
    assert status_payload["pending"] == 1
    assert note["metadata"]["repo_git_commit"] == commit
    assert b"Pinned analysis state." in download_note(client, admin_auth_headers, note)


def test_repo_cli_report_fail_silent_without_config(tmp_path, monkeypatch, capsys) -> None:
    _clear_repo_env(monkeypatch)
    monkeypatch.chdir(tmp_path)  # no config, no git repo

    lt_cli.main(["repo", "report", "--fail-silent"])  # must not raise

    assert capsys.readouterr().out == ""


def test_repo_cli_report_without_config_raises(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(LTValidationError):
        lt_cli.main(["repo", "report"])


def test_repo_finish_delivers_the_artifact_an_analysis_can_use(
    tmp_path, monkeypatch, capsys, client, admin_auth_headers
) -> None:
    _clear_repo_env(monkeypatch)
    commit = _init_git_repo(tmp_path)
    output = tmp_path / "results.csv"
    original = b"a,b\n1,2\n"
    output.write_bytes(original)
    monkeypatch.chdir(tmp_path)
    summary = "Decoded stimulus identity."
    with cli_tracker(client, admin_auth_headers, monkeypatch) as tracker:
        project = tracker.get_or_create_project(name="Run output").id
        lt_cli.main(["repo", "init", "--project", project])
        capsys.readouterr()
        lt_cli.main(["repo", "finish", "--artifact", output.name, "--summary", summary])
        payload = json.loads(capsys.readouterr().out)
        lt_cli.main(["repo", "sync"])
        [note] = tracker.list_notes(project_id=project)

    assert payload["command"] == "repo-finish"
    assert payload["event_type"] == "finish"
    assert payload["artifact_count"] == 1
    assert summary.encode() in download_note(client, admin_auth_headers, note)
    fields = analysis_fields_from_repo_note(note["metadata"])
    assert fields is not None
    assert fields["code_version"] == commit
    [reference] = fields["external_artifacts"]
    assert reference.metadata["title"] == output.name
    assert reference.uri == output.resolve().as_uri()
    assert reference.content_hash == "sha256:" + hashlib.sha256(original).hexdigest()


def test_repo_cli_report_artifact_missing_file_raises(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    lt_cli.main(["repo", "init", "--project", "project-1"])

    with pytest.raises(LTValidationError, match="not found"):
        lt_cli.main(["repo", "report", "--artifact", "missing.csv"])


# --- hook installer ---------------------------------------------------------


def test_install_hook_creates_managed_block(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)

    result = install_post_commit_hook(tmp_path, lt_command="/opt/venv/bin/lt")

    hook = tmp_path / ".git" / "hooks" / "post-commit"
    content = hook.read_text(encoding="utf-8")
    assert result["action"] == "installed"
    assert result["dry_run"] is False
    assert result["hook_path"] == result["hook"] == str(hook)
    assert content.startswith("#!/usr/bin/env sh")
    assert HOOK_BEGIN_MARKER in content
    assert HOOK_END_MARKER in content
    assert "LT='/opt/venv/bin/lt'" in content  # sh-single-quoted, injection-proof
    assert "repo report >" in content
    # stdout is suppressed but stderr passes through: the skip notice and the
    # sync diagnostic must reach the person committing.
    report_line = next(line for line in content.splitlines() if "repo report" in line)
    assert "2>&1" not in report_line
    assert "lt outbox sync" in report_line
    assert report_line.index("lt outbox sync") < report_line.index("lt outbox status")
    # The config the hook needs is pinned at install time.
    assert "repo.json" in content
    assert "LAB_TRACKER_REPO_CONFIG" in content
    assert "LAB_TRACKER_BASE_URL" not in content  # only baked when asked for
    assert hook.stat().st_mode & 0o111  # executable


def test_install_hook_requires_repo_config(tmp_path, monkeypatch) -> None:
    """A hook installed without a config would no-op on every commit — refuse."""

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)

    with pytest.raises(LTValidationError, match="lt repo init"):
        install_post_commit_hook(tmp_path, lt_command="lt")


def test_install_hook_is_idempotent_and_updates_in_place(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)

    install_post_commit_hook(tmp_path, lt_command="/old/lt")
    result = install_post_commit_hook(tmp_path, lt_command="/new/lt")

    content = (tmp_path / ".git" / "hooks" / "post-commit").read_text(encoding="utf-8")
    assert result["action"] == "updated"
    assert "/new/lt" in content
    assert "/old/lt" not in content
    assert content.count(HOOK_BEGIN_MARKER) == 1


def test_install_hook_refuses_foreign_hook_without_force(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho custom hook\nexit 0\n", encoding="utf-8")

    with pytest.raises(LTValidationError):
        install_post_commit_hook(tmp_path, lt_command="lt")

    merged = install_post_commit_hook(tmp_path, lt_command="lt", force=True)
    content = hook.read_text(encoding="utf-8")
    assert merged["action"] == "prepended"
    assert "echo custom hook" in content  # foreign hook preserved
    # The managed block must run BEFORE the foreign body, so a trailing
    # `exit 0`/`exec` there cannot turn provenance capture into dead code.
    assert content.index(HOOK_END_MARKER) < content.index("echo custom hook")


def test_install_hook_refuses_non_sh_foreign_hook(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/usr/bin/env python3\nprint('custom')\n", encoding="utf-8")

    # Merging sh code into a python hook would syntax-error every commit.
    with pytest.raises(LTValidationError, match="non-sh interpreter"):
        install_post_commit_hook(tmp_path, lt_command="lt", force=True)


def test_install_hook_rejects_corrupted_markers(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    # END before BEGIN (e.g. a botched merge) must not become a silent no-op.
    hook.write_text(
        f"#!/bin/sh\n{HOOK_END_MARKER}\necho x\n{HOOK_BEGIN_MARKER}\n",
        encoding="utf-8",
    )

    with pytest.raises(LTValidationError, match="out of order"):
        install_post_commit_hook(tmp_path, lt_command="lt")


def test_install_hook_rejects_non_utf8_foreign_hook(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\n# ma\xeetre hook by Ren\xe9\n")

    with pytest.raises(LTValidationError, match="not UTF-8"):
        install_post_commit_hook(tmp_path, lt_command="lt")


def test_install_hook_quotes_shell_metacharacters_in_lt_path(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)

    install_post_commit_hook(tmp_path, lt_command="/opt/john$doe/`hostname`/lt")

    content = (tmp_path / ".git" / "hooks" / "post-commit").read_text(encoding="utf-8")
    # The raw path sits inside single quotes, so $doe cannot expand and the
    # backticked command substitution cannot execute at commit time.
    assert "LT='/opt/john$doe/`hostname`/lt'" in content


def test_install_hook_outside_git_repo_raises(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)

    with pytest.raises(LTValidationError):
        install_post_commit_hook(tmp_path)


def test_install_hook_converts_windows_paths_for_sh(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)

    install_post_commit_hook(tmp_path, lt_command="C:\\venv\\Scripts\\lt.exe")

    content = (tmp_path / ".git" / "hooks" / "post-commit").read_text(encoding="utf-8")
    assert "LT='C:/venv/Scripts/lt.exe'" in content
    assert "\\" not in content.split(HOOK_BEGIN_MARKER, 1)[1]


@pytest.mark.skipif(sys.platform == "win32", reason="sh hook execution test is POSIX-only")
def test_installed_hook_records_commit_end_to_end(tmp_path, monkeypatch) -> None:
    """A real `git commit` fires the hook, which writes an outbox event."""

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    lt_cli.main(["repo", "init", "--project", "project-1"])
    # Call this checkout's CLI directly: `lt` may not be on the hook's PATH.
    lt_shim = tmp_path / "lt-shim"
    lt_shim.write_text(
        "#!/usr/bin/env sh\n"
        f'exec "{sys.executable}" -m lab_tracker_client "$@"\n',
        encoding="utf-8",
    )
    lt_shim.chmod(0o755)
    install_post_commit_hook(tmp_path, lt_command=str(lt_shim))

    (tmp_path / "analysis.py").write_text("print('v2')\n", encoding="utf-8")
    _git(tmp_path, "add", "analysis.py")
    _git(tmp_path, "commit", "-q", "-m", "second analysis")
    commit = _git(tmp_path, "rev-parse", "HEAD")

    outbox = tmp_path / ".lab-tracker" / "outbox" / "repo"
    events = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(outbox.glob("*.json"))]
    assert any(e["source"]["git_commit"] == commit for e in events)


@pytest.mark.skipif(sys.platform == "win32", reason="sh hook execution test is POSIX-only")
def test_forced_hook_runs_before_foreign_exit_end_to_end(tmp_path, monkeypatch) -> None:
    """With a foreign hook ending in `exit 0`, capture must still happen."""

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    lt_cli.main(["repo", "init", "--project", "project-1"])
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho custom hook\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    lt_shim = tmp_path / "lt-shim"
    lt_shim.write_text(
        "#!/usr/bin/env sh\n"
        f'exec "{sys.executable}" -m lab_tracker_client "$@"\n',
        encoding="utf-8",
    )
    lt_shim.chmod(0o755)
    install_post_commit_hook(tmp_path, lt_command=str(lt_shim), force=True)

    (tmp_path / "analysis.py").write_text("print('v4')\n", encoding="utf-8")
    _git(tmp_path, "add", "analysis.py")
    _git(tmp_path, "commit", "-q", "-m", "capture survives foreign exit 0")
    commit = _git(tmp_path, "rev-parse", "HEAD")

    outbox = tmp_path / ".lab-tracker" / "outbox" / "repo"
    events = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(outbox.glob("*.json"))]
    assert any(e["source"]["git_commit"] == commit for e in events)


@pytest.mark.skipif(sys.platform == "win32", reason="sh hook execution test is POSIX-only")
def test_hook_never_blocks_commit_when_lt_fails(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    _init_repo_config(tmp_path)
    # lt itself is broken (exit 1) -> report fails; the commit must still succeed.
    broken_lt = tmp_path / "broken-lt"
    broken_lt.write_text("#!/usr/bin/env sh\nexit 1\n", encoding="utf-8")
    broken_lt.chmod(0o755)
    install_post_commit_hook(tmp_path, lt_command=str(broken_lt))

    (tmp_path / "analysis.py").write_text("print('v3')\n", encoding="utf-8")
    _git(tmp_path, "add", "analysis.py")
    _git(tmp_path, "commit", "-q", "-m", "commit survives broken hook")

    assert _git(tmp_path, "log", "-1", "--pretty=%s") == "commit survives broken hook"


# --- cross-adapter coexistence (lt-81s6.17) ----------------------------------


def test_install_hook_refuses_graph_draft_hook_without_force(tmp_path, monkeypatch) -> None:
    """Two Lab Tracker capture hooks would record every commit twice."""

    from lab_tracker_client.hooks import HOOK_BLOCK_BEGIN, HOOK_BLOCK_END

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        f"#!/usr/bin/env sh\n{HOOK_BLOCK_BEGIN}\n: draft capture\n{HOOK_BLOCK_END}\n",
        encoding="utf-8",
    )

    with pytest.raises(LTValidationError, match="lt git snapshot"):
        install_post_commit_hook(tmp_path, lt_command="lt")

    forced = install_post_commit_hook(tmp_path, lt_command="lt", force=True)
    content = hook.read_text(encoding="utf-8")
    assert forced["action"] == "prepended"
    assert HOOK_BLOCK_BEGIN in content  # foreign draft block preserved
    assert HOOK_BEGIN_MARKER in content


def test_install_hook_updates_own_block_despite_draft_block(tmp_path, monkeypatch) -> None:
    """A deliberately-forced dual setup must stay idempotently updatable."""

    from lab_tracker_client.hooks import HOOK_BLOCK_BEGIN, HOOK_BLOCK_END

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    hook = tmp_path / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        f"#!/usr/bin/env sh\n{HOOK_BLOCK_BEGIN}\n: draft capture\n{HOOK_BLOCK_END}\n",
        encoding="utf-8",
    )
    install_post_commit_hook(tmp_path, lt_command="/old/lt", force=True)

    # Re-running WITHOUT force updates our own block in place.
    result = install_post_commit_hook(tmp_path, lt_command="/new/lt")

    content = hook.read_text(encoding="utf-8")
    assert result["action"] == "updated"
    assert "/new/lt" in content
    assert "/old/lt" not in content
    assert HOOK_BLOCK_BEGIN in content  # draft block untouched


def test_install_hook_refuses_when_no_lt_can_be_found(tmp_path, monkeypatch) -> None:
    import shutil

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    real_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **k: None if name == "lt" else real_which(name)
    )
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-venv" / "bin" / "python"))

    with pytest.raises(LTValidationError, match="--lt-command"):
        install_post_commit_hook(tmp_path)

    assert not (tmp_path / ".git" / "hooks" / "post-commit").exists()


def test_install_hook_falls_back_to_the_interpreter_sibling_lt(tmp_path, monkeypatch) -> None:
    import shutil

    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    real_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **k: None if name == "lt" else real_which(name)
    )
    bin_dir = tmp_path / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    sibling = bin_dir / ("lt.exe" if sys.platform == "win32" else "lt")
    sibling.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))

    result = install_post_commit_hook(tmp_path)

    assert result["lt_command"] == str(sibling).replace("\\", "/")


@pytest.mark.skipif(sys.platform == "win32", reason="sh hook execution test is POSIX-only")
def test_hook_warns_when_lt_is_not_found_at_commit_time(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    install_post_commit_hook(tmp_path, lt_command=str(tmp_path / "missing" / "lt"))

    (tmp_path / "analysis.py").write_text("print('v5')\n", encoding="utf-8")
    _git(tmp_path, "add", "analysis.py")
    completed = subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-q", "-m", "lt missing"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "lab-tracker:" in completed.stderr
    assert "not found" in completed.stderr
    assert _git(tmp_path, "log", "-1", "--pretty=%s") == "lt missing"


# --- commit filter ------------------------------------------------------------


def test_capture_commit_skips_merge_commit_and_logs_it(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    config = init_config(project_id="project-1")
    merge = _merge_commit(tmp_path)

    record, path, action = capture_commit(config)

    assert action == "skipped"
    assert record["reason"] == "merge_commit"
    assert record["git_commit"] == merge
    assert record["adapter"] == "lt-repo"
    outbox = config.outbox_path()
    assert path == outbox / ".skipped-commits.jsonl"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert list(outbox.glob("*.json")) == []  # nothing rendered, nothing queued
    status = outbox_status(outbox)
    assert status["skipped_commits"] == 1
    assert status["total"] == 0


def test_capture_commit_force_capture_records_a_fixup_commit(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    config = init_config(project_id="project-1")
    fixup = _commit_file(tmp_path, "analysis.py", "print('fix')\n", "fixup! initial analysis")

    assert capture_commit(config)[2] == "skipped"
    event, path, action = capture_commit(config, force_capture=True)

    assert action == "captured"
    assert event["source"]["git_commit"] == fixup
    assert path.exists()
    assert outbox_status(config.outbox_path())["skipped_commits"] == 1


def test_repo_commit_event_honours_diff_env_and_lifts_truncation_metadata(
    tmp_path, monkeypatch
) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    config = init_config(project_id="project-1")
    monkeypatch.setenv("LAB_TRACKER_GIT_MAX_DIFF_LINES", "1")

    event, _path, _action = capture_commit(config)

    assert "truncated" in event["payload"]["body"]
    assert event["source"]["git_diff_truncated"] is True
    assert event["source"]["git_max_diff_lines"] == 1
    metadata = event_metadata(
        event, source_uri="file:///event", source_external_id="local@x", content_hash="h"
    )
    assert metadata["repo_git_diff_truncated"] is True
    assert metadata["repo_git_max_diff_lines"] == 1


def test_repo_commit_event_carries_conventions_snapshot_hash(tmp_path, monkeypatch, capsys) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    _commit_file(
        tmp_path, "AGENTS.md", "# Conventions\n\nCall controls `parental`.\n", "conventions"
    )
    lt_cli.main(["agent-context", "add", "AGENTS.md", "--repo", str(tmp_path), "--yes"])
    capsys.readouterr()
    config = init_config(project_id="project-1")

    event, _path, _action = capture_commit(config)

    snapshot_hash = event["source"][REPOSITORY_CONVENTIONS_HASH_METADATA_KEY]
    assert snapshot_hash
    snapshot = json.loads(event["source"][REPOSITORY_CONVENTIONS_METADATA_KEY])
    assert snapshot["documents"][0]["paths"] == ["AGENTS.md"]
    metadata = event_metadata(
        event, source_uri="file:///event", source_external_id="local@x", content_hash="h"
    )
    assert metadata[REPOSITORY_CONVENTIONS_HASH_METADATA_KEY] == snapshot_hash


# --- hook block + merge -------------------------------------------------------


def test_hook_block_lets_stderr_through_and_bakes_optional_base_url() -> None:
    block = hook_managed_block("/opt/lt", "/repo/.lab-tracker/repo.json")
    report_line = next(line for line in block.splitlines() if "repo report" in line)

    assert ">/dev/null" in report_line
    assert "2>&1" not in report_line
    assert "LAB_TRACKER_BASE_URL" not in block
    assert block.index("lt outbox sync") < block.index("lt outbox status")

    baked = hook_managed_block("/opt/lt", "/repo/.lab-tracker/repo.json", base_url="http://lab:8000")
    assert 'if [ -z "$LAB_TRACKER_BASE_URL" ]; then' in baked
    assert "LAB_TRACKER_BASE_URL='http://lab:8000'" in baked
    assert "export LAB_TRACKER_BASE_URL" in baked


def test_merge_hook_text_migrates_graph_draft_block_in_place(tmp_path) -> None:
    from lab_tracker_client.hooks import HOOK_BLOCK_BEGIN, HOOK_BLOCK_END

    block = hook_managed_block("/opt/lt", "/repo/.lab-tracker/repo.json")
    existing = (
        "#!/bin/sh\necho before\n"
        f"{HOOK_BLOCK_BEGIN}\n: legacy snapshot\n{HOOK_BLOCK_END}\n"
        "echo after\n"
    )
    hook_path = tmp_path / "post-commit"

    updated, action = merge_hook_text(
        existing, block, hook_path=hook_path, force=False, migrate_legacy=True
    )

    assert action == "migrated"
    assert "echo before" in updated
    assert "echo after" in updated
    assert ": legacy snapshot" not in updated
    assert HOOK_BLOCK_BEGIN not in updated
    assert HOOK_BLOCK_END not in updated
    assert updated.count(HOOK_BEGIN_MARKER) == 1
    assert updated.index("echo before") < updated.index(HOOK_BEGIN_MARKER)
    assert updated.index(HOOK_END_MARKER) < updated.index("echo after")

    # Without migration the legacy block is still refused (or prepended under --force).
    with pytest.raises(LTValidationError, match="lt git snapshot"):
        merge_hook_text(existing, block, hook_path=hook_path, force=False, migrate_legacy=False)
    forced, forced_action = merge_hook_text(
        existing, block, hook_path=hook_path, force=True, migrate_legacy=False
    )
    assert forced_action == "prepended"
    assert HOOK_BLOCK_BEGIN in forced


def test_install_hook_dry_run_writes_nothing_and_returns_diff(tmp_path, monkeypatch) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)

    result = install_post_commit_hook(tmp_path, lt_command="/opt/lt", dry_run=True)

    assert result["dry_run"] is True
    assert result["action"] == "installed"
    assert f"+{HOOK_BEGIN_MARKER}" in result["diff"]
    assert not (tmp_path / ".git" / "hooks" / "post-commit").exists()


# --- lt repo report drains after capture --------------------------------------


def test_repo_report_drains_outbox_after_capture(tmp_path, monkeypatch, capsys) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    lt_cli.main(["repo", "init", "--project", "project-1"])
    capsys.readouterr()
    fake = _FakeSyncClient()
    monkeypatch.setattr(
        lt_cli.LabTracker,
        "from_env",
        classmethod(lambda cls: fake),  # noqa: ARG005
    )

    lt_cli.main(["repo", "report"])
    payload = json.loads(capsys.readouterr().out)

    assert payload["action"] == "captured"
    assert payload["sync"]["processed"] == 1
    assert payload["sync"]["results"][0]["action"] == "imported"
    assert payload["sync"]["errors"] == []
    assert fake.draft_requests == []  # a commit never requests drafts for others
    event = json.loads(Path(payload["event_path"]).read_text(encoding="utf-8"))
    assert event["sync"]["status"] == "synced"


def test_repo_report_sync_failure_exits_nonzero_with_actionable_stderr(
    tmp_path, monkeypatch, capsys
) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    lt_cli.main(["repo", "init", "--project", "project-1"])
    capsys.readouterr()

    def _unavailable(cls):  # noqa: ARG001
        raise RuntimeError("client unavailable")

    monkeypatch.setattr(lt_cli.LabTracker, "from_env", classmethod(_unavailable))

    with pytest.raises(SystemExit) as excinfo:
        lt_cli.main(["repo", "report"])
    out, err = capsys.readouterr()

    assert excinfo.value.code == 1  # the hook's || warning stays reachable
    payload = json.loads(out)
    assert payload["action"] == "captured"
    assert payload["sync_error"] == "client unavailable"
    assert "repo capture did not fully sync" in err
    assert "lt outbox sync" in err
    assert err.index("lt outbox sync") < err.index("lt outbox status")
    assert "1 event" in err
    # The event is durable and still pending for a later drain.
    lt_cli.main(["repo", "status"])
    assert json.loads(capsys.readouterr().out)["pending"] == 1


def test_repo_report_skip_notice_reaches_stderr_and_exit_zero(
    tmp_path, monkeypatch, capsys
) -> None:
    _clear_repo_env(monkeypatch)
    _init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    lt_cli.main(["repo", "init", "--project", "project-1"])
    capsys.readouterr()
    merge = _merge_commit(tmp_path)

    lt_cli.main(["repo", "report"])  # exit 0: nothing to warn about
    out, err = capsys.readouterr()

    payload = json.loads(out)
    assert payload["action"] == "skipped"
    assert payload["git_commit"] == merge
    assert payload["skip_reason"] == "merge_commit"
    assert payload["skipped_total"] == 1
    assert payload["skip_log"].endswith(".skipped-commits.jsonl")
    assert "sync" not in payload
    assert "skipped commit" in err
    assert "merge_commit" in err
    assert "--force-capture" in err
    assert list((tmp_path / ".lab-tracker" / "outbox" / "repo").glob("*.json")) == []
    lt_cli.main(["repo", "status"])
    assert json.loads(capsys.readouterr().out)["skipped_commits"] == 1

    lt_cli.main(["repo", "report", "--force-capture", "--no-sync"])
    forced = json.loads(capsys.readouterr().out)
    assert forced["action"] == "captured"
    assert forced["git_commit"] == merge


def test_repo_install_hook_delegates_to_single_installer(tmp_path, monkeypatch, capsys) -> None:
    _clear_repo_env(monkeypatch)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "lt-home"))
    _init_git_repo(tmp_path)
    _init_repo_config(tmp_path)
    config_path = tmp_path / ".lab-tracker" / "repo.json"
    config_before = config_path.read_bytes()

    lt_cli.main(["repo", "install-hook", "--repo", str(tmp_path), "--lt-command", "/opt/lt"])
    payload = json.loads(capsys.readouterr().out)

    assert payload["command"] == "repo-install-hook"
    assert payload["action"] == "created"
    assert payload["project_id"] == "project-1"
    content = (tmp_path / ".git" / "hooks" / "post-commit").read_text(encoding="utf-8")
    assert HOOK_BEGIN_MARKER in content
    assert "LT='/opt/lt'" in content
    assert config_path.read_bytes() == config_before  # an existing config is untouched
