import subprocess
from pathlib import Path

import pytest

import lab_tracker.artifact_resolution as artifact_resolution
from lab_tracker.artifact_resolution import (
    StoreHealthStatus,
    check_store_health,
)
from lab_tracker.git_remote_policy import (
    GitRemotePolicy,
)
from lab_tracker.models import StoreKind
from tests.artifacts.resolution.helpers import (
    _GIT_REMOTE,
    _data_store,
)


@pytest.mark.parametrize(
    "root_kind",
    ("existing", "missing", "relative"),
)
def test_legacy_check_store_health_local_fs_fails_closed_without_host_io_or_path_leak(
    root_kind,
    tmp_path,
    monkeypatch,
):
    root = {
        "existing": str(tmp_path),
        "missing": str(tmp_path / "secret-missing-root"),
        "relative": "secret-relative/root",
    }[root_kind]
    store = _data_store(StoreKind.LOCAL_FS, root)

    def unexpected_probe(*_args, **_kwargs):
        raise AssertionError("legacy local health reached a filesystem probe")

    monkeypatch.setattr(artifact_resolution.os.path, "realpath", unexpected_probe)
    monkeypatch.setattr(artifact_resolution.os.path, "isdir", unexpected_probe)

    health = check_store_health(store)

    assert health == artifact_resolution.StoreHealth(
        StoreHealthStatus.UNREACHABLE,
        artifact_resolution.LOCAL_STORE_HEALTH_FAILURE_DETAIL,
    )
    assert root not in str(health.to_json_dict())


def test_legacy_check_store_health_rclone_fails_closed_without_process_work(
    monkeypatch,
):
    store = _data_store(
        StoreKind.ONEDRIVE, "experiments", name="lab", credential_ref="lab-onedrive"
    )

    def unexpected_process(*_args, **_kwargs):
        raise AssertionError("legacy rclone health path reached a process")

    monkeypatch.setattr(subprocess, "run", unexpected_process)

    health = check_store_health(store)

    assert health.status is StoreHealthStatus.UNREACHABLE
    assert health.detail == "Rclone store health check failed."
    assert "lab-onedrive" not in str(health.to_json_dict())


def test_legacy_check_store_health_http_fails_closed_without_client_seam():
    secret = "legacy-http-target-must-not-escape"
    store = _data_store(
        StoreKind.HTTP,
        f"https://user:{secret}@files.example/base",
        name="web",
    )

    health = check_store_health(store)

    assert health.status is StoreHealthStatus.UNREACHABLE
    assert health.detail == "HTTP store health check failed."
    assert secret not in str(health.to_json_dict())
    with pytest.raises(TypeError):
        check_store_health(store, http_client=object())  # type: ignore[call-arg]


def test_check_store_health_database_is_unsupported():
    store = _data_store(StoreKind.DATABASE, "postgresql://lims", name="lims")
    health = check_store_health(store)
    assert health.status is StoreHealthStatus.UNSUPPORTED


def test_legacy_check_store_health_git_fails_closed_without_process_or_cwd_work(
    monkeypatch,
):
    secret = "legacy-git-target-must-not-escape"
    store = _data_store(
        StoreKind.GIT,
        f"https://git.example/{secret}.git",
        name="repo",
    )

    def unexpected_host_work(*_args, **_kwargs):
        raise AssertionError("legacy Git health path reached host work")

    monkeypatch.setattr(artifact_resolution.os.path, "realpath", unexpected_host_work)
    monkeypatch.setattr(artifact_resolution.os.path, "isdir", unexpected_host_work)
    monkeypatch.setattr(subprocess, "run", unexpected_host_work)

    health = check_store_health(store)

    assert health.status is StoreHealthStatus.UNREACHABLE
    assert health.detail == "Git store health check failed."
    assert secret not in str(health.to_json_dict())


@pytest.mark.parametrize(
    ("keyword", "value"),
    (
        ("http_timeout", 1.0),
        ("rclone_runner", object()),
        ("git_runner", object()),
        ("git_executor", object()),
        ("git_remote_policy", GitRemotePolicy.deny_all()),
        ("git_health_cwd", Path(".")),
        ("git_binary", "git"),
        ("git_allow_protocol", "https"),
        ("git_deadline_seconds", 1.0),
        ("git_clock", lambda: 0.0),
    ),
)
def test_legacy_check_store_health_rejects_removed_process_probe_kwargs(
    keyword,
    value,
):
    store = _data_store(StoreKind.GIT, _GIT_REMOTE, name="repo")

    with pytest.raises(TypeError):
        check_store_health(store, **{keyword: value})
