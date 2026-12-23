from __future__ import annotations

import pytest

from lab_tracker.application.store_health_queries import (
    LOCAL_STORE_HEALTH_UNSUPPORTED_MESSAGE,
)
from lab_tracker.bounded_subprocess import ProcessResult
from lab_tracker.http_store_health import HttpStoreHealthProbe
from lab_tracker.local_filesystem_authority import LocalFilesystemAuthority
from lab_tracker.local_filesystem_operations import BoundedLocalFilesystemOperations
from lab_tracker.local_store_health import LocalStoreHealthProbe
from lab_tracker.models import StoreKind
from lab_tracker.outbound_http import OutboundHttpPolicy
from lab_tracker.rclone_remote_policy import RcloneRemotePolicy
from lab_tracker.rclone_store_health import RcloneStoreHealthProbe
from lab_tracker.store_health import (
    RCLONE_STORE_HEALTH_FAILURE_DETAIL,
    STORE_HEALTH_PROBE_UNAVAILABLE_MESSAGE,
    CachedStoreHealthProbe,
)
from tests.storage.routes.helpers import (
    create_project,
    data_store_not_found_body,
    install_local_health,
    seed_legacy_data_store,
    store_payload,
)
from tests.support.http import (
    FakeAddressResolver,
    FakeSafeHttpClient,
)


@pytest.mark.usefixtures("store_grant")
def test_data_store_health_local_fs(client, admin_auth_headers, tmp_path):
    install_local_health(client, tmp_path)
    project_id = create_project(client, admin_auth_headers, "Health project")
    store_id = client.post(
        "/data-stores",
        json=store_payload(project_id, name="lab-fs", kind="local_fs", root=str(tmp_path)),
        headers=admin_auth_headers,
    ).json()["data"]["store_id"]

    healthy = client.get(f"/data-stores/{store_id}/health", headers=admin_auth_headers)
    assert healthy.status_code == 200, healthy.text
    assert healthy.json()["data"]["status"] == "unsupported"
    assert (
        healthy.json()["data"]["detail"] == LOCAL_STORE_HEALTH_UNSUPPORTED_MESSAGE
    )


@pytest.mark.usefixtures("store_grant")
def test_data_store_health_local_fs_missing_root(client, admin_auth_headers, tmp_path):
    install_local_health(client, tmp_path)
    project_id = create_project(client, admin_auth_headers, "Unhealthy project")
    missing = str(tmp_path / "does-not-exist")
    store_id = client.post(
        "/data-stores",
        json=store_payload(project_id, name="lab-fs", kind="local_fs", root=missing),
        headers=admin_auth_headers,
    ).json()["data"]["store_id"]

    response = client.get(f"/data-stores/{store_id}/health", headers=admin_auth_headers)
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["status"] == "unsupported"
    assert body["kind"] == "local_fs"
    assert body["detail"] == LOCAL_STORE_HEALTH_UNSUPPORTED_MESSAGE


@pytest.mark.usefixtures("store_grant")
def test_data_store_health_local_fs_defaults_to_denied_and_redacted(
    client,
    admin_auth_headers,
    tmp_path,
):
    secret = "default-denied-local-root"
    root = tmp_path / secret
    project_id = create_project(client, admin_auth_headers, "Denied local health")
    store_id = client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name="denied-local",
            kind="local_fs",
            root=str(root),
        ),
        headers=admin_auth_headers,
    ).json()["data"]["store_id"]

    class RecordingExecutor:
        def __init__(self):
            self.calls = []

        def run(self, command, **kwargs):
            self.calls.append((command, kwargs))
            raise AssertionError("deny-all local health reached the process executor")

    executor = RecordingExecutor()
    operations = BoundedLocalFilesystemOperations(
        authority=LocalFilesystemAuthority.from_roots([]),
        executor=executor,
    )
    client.app.state.store_health_checker = CachedStoreHealthProbe(
        LocalStoreHealthProbe(
            inspector=operations,
        )
    )

    response = client.get(
        f"/data-stores/{store_id}/health",
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "unsupported"
    assert (
        response.json()["data"]["detail"] == LOCAL_STORE_HEALTH_UNSUPPORTED_MESSAGE
    )
    assert secret not in response.text
    assert executor.calls == []


def test_git_store_health_uses_installed_policy_without_leaking_credentials(
    client,
    admin_auth_headers,
):
    project_id = create_project(client, admin_auth_headers, "Git health project")
    secret = "git-health-secret-must-not-leak"
    store_id = seed_legacy_data_store(
        client,
        project_id=project_id,
        name="analysis-repository",
        kind=StoreKind.GIT,
        root=f"https://operator:{secret}@git.example/lab/repository.git",
    )

    workdir = client.app.state.git_health_workdir
    assert workdir.is_dir()
    assert list(workdir.iterdir()) == []
    assert not (workdir / ".git").exists()

    response = client.get(
        f"/data-stores/{store_id}/health",
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "unsupported"
    assert (
        response.json()["data"]["detail"] == STORE_HEALTH_PROBE_UNAVAILABLE_MESSAGE
    )
    assert secret not in response.text
    assert list(workdir.iterdir()) == []
    assert not (workdir / ".git").exists()


@pytest.mark.usefixtures("store_grant")
def test_rclone_store_health_route_denies_before_process_and_redacts_target(
    client,
    admin_auth_headers,
):
    project_id = create_project(client, admin_auth_headers, "Rclone health project")
    secret = "rclone-health-secret-must-not-leak"
    store_id = client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name="remote-archive",
            kind="rclone",
            root="/private/archive",
            credential_ref=secret,
        ),
        headers=admin_auth_headers,
    ).json()["data"]["store_id"]

    class RecordingExecutor:
        def __init__(self):
            self.calls = []

        def run(self, command, **kwargs):
            self.calls.append((command, kwargs))
            return ProcessResult(
                returncode=0,
                stdout=b"",
                stdout_bytes=0,
                stderr_bytes=0,
            )

    executor = RecordingExecutor()
    client.app.state.store_health_checker = CachedStoreHealthProbe(
        RcloneStoreHealthProbe(
            policy=RcloneRemotePolicy.deny_all(),
            executor=executor,
        )
    )

    response = client.get(
        f"/data-stores/{store_id}/health",
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    # The store is operator-approved, so use-time revalidation passes and the
    # request reaches the rclone probe; the deny-all remote allowlist is what
    # refuses it, before any argv is composed or any process is spawned.
    assert response.json()["data"] == {
        "store_id": store_id,
        "kind": "rclone",
        "status": "unreachable",
        "detail": RCLONE_STORE_HEALTH_FAILURE_DETAIL,
    }
    assert secret not in response.text
    assert "remote-archive" not in response.text
    assert "/private/archive" not in response.text
    assert executor.calls == []


def test_http_store_health_route_redacts_the_authoritative_selected_target(
    client,
    admin_auth_headers,
):
    project_id = create_project(client, admin_auth_headers, "HTTP health project")
    secret = "http-health-secret-must-not-leak"
    store_id = seed_legacy_data_store(
        client,
        project_id=project_id,
        name="remote-http-store",
        kind=StoreKind.HTTP,
        root="https://allowed.example/safe-root",
        endpoint=f"https://operator:{secret}@denied.example/private",
        credential_ref=f"vault:{secret}",
    )
    dns = FakeAddressResolver({"allowed.example": ["93.184.216.34"]})
    http_client = FakeSafeHttpClient(())
    client.app.state.store_health_checker = CachedStoreHealthProbe(
        HttpStoreHealthProbe(
            policy=OutboundHttpPolicy(address_resolver=dns),
            client=http_client,
        )
    )

    response = client.get(
        f"/data-stores/{store_id}/health",
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["data"] == {
        "store_id": store_id,
        "kind": "http",
        "status": "unsupported",
        "detail": STORE_HEALTH_PROBE_UNAVAILABLE_MESSAGE,
    }
    assert secret not in response.text
    assert "denied.example" not in response.text
    assert "allowed.example" not in response.text
    assert dns.calls == []
    assert http_client.calls == []


@pytest.mark.usefixtures("store_grant")
def test_data_store_health_denied_for_unauthorized_project(
    client, scoped_project_member, admin_auth_headers, tmp_path
):
    store_id = client.post(
        "/data-stores",
        json=store_payload(
            scoped_project_member.hidden_project_id,
            name="lab-fs",
            kind="local_fs",
            root=str(tmp_path),
        ),
        headers=admin_auth_headers,
    ).json()["data"]["store_id"]

    response = client.get(
        f"/data-stores/{store_id}/health", headers=scoped_project_member.member_headers
    )
    assert response.status_code == 404
    assert response.json() == data_store_not_found_body()
