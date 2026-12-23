"""Apply startup settings through the app's artifact and store health services."""

from __future__ import annotations

import hashlib
import os
import stat
from contextlib import contextmanager
from uuid import uuid4

import pytest
from fastapi import FastAPI

from lab_tracker.app_parts import runtime as runtime_module
from lab_tracker.app_parts.runtime import build_app_runtime, configure_app_state
from lab_tracker.artifact_resolution import ResolutionStatus, store_relative_reference
from lab_tracker.bounded_subprocess import BoundedSubprocessExecutor, ProcessResult
from lab_tracker.config import Settings
from lab_tracker.models import StoreKind
from lab_tracker.store_health import StoreHealthStatus, StoreProbeTarget
from tests.support.http import FakeHttpResponse, FakeSafeHttpClient
from tests.support.store_authority import bound_authority_proof


@contextmanager
def _running_services(**overrides):
    settings = Settings(
        _env_file=None,
        database_url="sqlite+pysqlite:///:memory:",
        **overrides,
    )
    runtime = build_app_runtime(settings, verify_schema=False)
    app = FastAPI()
    try:
        configure_app_state(app, runtime)
        yield app.state
    finally:
        runtime.engine.dispose()
        runtime.cleanup_git_health_workdir()


def _resolve(services, proof, expected):
    target = store_relative_reference(
        proof, path="data.csv", content_hash="sha256:" + hashlib.sha256(expected).hexdigest()
    )
    assert target is not None
    return services.resolver_registry.resolve_prepared(target)


def _health(services, proof):
    return services.store_health_checker(StoreProbeTarget.from_authority_proof(proof)).status


def test_local_artifacts_use_configured_roots_and_recovery_budget(tmp_path, monkeypatch):
    selected = tmp_path / "selected"
    other = tmp_path / "other"
    content = b"replicate,score\n1,42\n"
    for root in (selected, other):
        root.mkdir()
        (root / "data.csv").write_bytes(content)
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_ALLOWED_ROOTS", str(other))
    allowed = bound_authority_proof(kind=StoreKind.LOCAL_FS, root=str(selected))
    denied = bound_authority_proof(kind=StoreKind.LOCAL_FS, root=str(other))
    with _running_services(
        resolver_allowed_roots=str(selected),
        resolver_recovery=True,
        resolver_recovery_max_bytes=1_048_576,
        resolver_recovery_max_files=23,
        resolver_recovery_max_directories=29,
    ) as services:
        assert _resolve(services, allowed, content).content == content
        assert _resolve(services, denied, content).status == ResolutionStatus.UNRESOLVED
        assert _health(services, allowed) == StoreHealthStatus.UNSUPPORTED
        (selected / "data.csv").rename(selected / "renamed.csv")
        assert _resolve(services, allowed, content).content == content
        too_large = b"x" * 1_048_577
        (selected / "data.csv").write_bytes(too_large)
        assert _resolve(services, allowed, too_large).content is None


def test_http_health_and_artifacts_apply_the_same_network_allowance(monkeypatch):
    data = b"one,two\n"
    http = FakeSafeHttpClient([FakeHttpResponse(), FakeHttpResponse(chunks=[data])])
    monkeypatch.setattr(runtime_module, "SafeHttpClient", lambda **kwargs: http)
    allowed = bound_authority_proof(kind=StoreKind.HTTP, root="http://10.20.1.7/archive")
    denied = bound_authority_proof(kind=StoreKind.HTTP, root="http://10.30.1.7/archive")
    with _running_services(
        resolver_http_allowed_authorities="http://10.20.1.7",
        resolver_http_allowed_networks="10.20.0.0/16",
        resolver_http_deadline_seconds=12.5,
    ) as services:
        assert _health(services, denied) == StoreHealthStatus.UNREACHABLE
        assert _resolve(services, denied, data).status == ResolutionStatus.UNRESOLVED
        assert not http.calls
        assert _health(services, allowed) == StoreHealthStatus.HEALTHY
        assert _resolve(services, allowed, data).content == data
    assert [method for method, _ in http.calls] == ["HEAD", "GET"]
    assert all(0 < deadline.remaining() <= 12.5 for deadline in http.deadlines)


def test_remote_health_only_contacts_configured_stores_and_reuses_results(monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_RCLONE_ALLOWED_REMOTES", "environment-remote")
    monkeypatch.setenv("LAB_TRACKER_GIT_ALLOWED_REMOTES", "https://environment.example/ignored")
    commands = []

    def remote_process(self, command, *, deadline, **kwargs):
        commands.append((command, deadline.remaining()))
        output = (command[-1] + "\n").encode() if "--get-url" in command else b""
        return ProcessResult(returncode=0, stdout=output, stdout_bytes=len(output), stderr_bytes=0)

    monkeypatch.setattr(BoundedSubprocessExecutor, "run", remote_process)
    with _running_services(
        rclone_allowed_remotes="settings-remote",
        git_allowed_remotes="https://settings.example/lab",
        resolver_subprocess_deadline_seconds=7.25,
        store_health_cache_max_entries=2,
        store_health_cache_ttl_seconds=60,
        store_health_singleflight_wait_seconds=2.25,
    ) as services:
        for site, path, status in (
            ("environment", "ignored", StoreHealthStatus.UNREACHABLE),
            ("settings", "lab", StoreHealthStatus.HEALTHY),
        ):
            git = bound_authority_proof(
                kind=StoreKind.GIT, root=f"https://{site}.example/{path}/repo.git"
            )
            remote = bound_authority_proof(
                kind=StoreKind.RCLONE, root="/", credential_ref=f"{site}-remote"
            )
            assert _health(services, git) == status
            assert _health(services, remote) == status
            if site == "environment":
                assert not commands
        assert {cmd[0] for cmd, _ in commands} == {"rclone", "git"}
        assert all(0 < remaining <= 7.25 for _, remaining in commands)
        count = len(commands)
        assert _health(services, git) == _health(services, remote) == StoreHealthStatus.HEALTHY
        assert len(commands) == count


def test_git_health_workdir_is_private_and_cleanup_is_repeatable():
    with _running_services() as services:
        workdir = services.git_health_workdir
        assert not list(workdir.iterdir())
        if os.name != "nt":
            assert stat.S_IMODE(workdir.stat().st_mode) == 0o700
        services.cleanup_git_health_workdir()
        services.cleanup_git_health_workdir()
        assert not workdir.exists()


@pytest.mark.parametrize(
    "scope,per_actor,total", [("artifact_resolution", 3, 5), ("store_health", 2, 3)]
)
def test_configured_limits_bound_concurrent_work_per_actor_and_across_actors(
    scope, per_actor, total
):
    with _running_services(
        **{
            scope + "_global_in_flight_limit": total,
            scope + "_per_actor_in_flight_limit": per_actor,
        }
    ) as services:
        admission = getattr(services, scope + "_admission")
        first, second = uuid4(), uuid4()
        leases = [admission.try_acquire(first) for _ in range(per_actor)]
        assert admission.try_acquire(first) is None
        leases.extend(admission.try_acquire(second) for _ in range(total - per_actor))
        assert admission.try_acquire(uuid4()) is None
        for lease in leases:
            assert lease is not None
            lease.release()
        resumed = admission.try_acquire(first)
        assert resumed is not None
        resumed.release()
