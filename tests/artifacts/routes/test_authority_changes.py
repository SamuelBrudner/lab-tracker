from uuid import UUID

import pytest

from lab_tracker.artifact_resolution import (
    GitResolver,
    HttpResolver,
    RcloneResolver,
    ResolverRegistry,
)
from lab_tracker.data_store_definition import ValidatedDataStoreDefinition
from lab_tracker.git_remote_policy import GitRemotePolicy
from lab_tracker.models import StoreCapability, StoreKind
from lab_tracker.outbound_http import OutboundHttpPolicy
from lab_tracker.store_authority_registry import ProjectStoreScope
from tests.artifacts.routes.helpers import create_remote_store, rclone_policy
from tests.support.api import (
    TEST_STORE_AUTHORITY_GRANT_ID,
    install_use_time_store_authority,
)
from tests.support.artifacts import create_dataset_with_artifact, sha256
from tests.support.http import (
    FakeAddressResolver,
    FakeHttpResponse,
    FakeSafeHttpClient,
)
from tests.support.store_authority import (
    empty_registry,
    grant_payload,
    registry_from_grants,
)


class _ZeroCallProcessSpy:
    """Process seam that records every attempted command and never runs one."""

    def __init__(self):
        self.calls: list[tuple[list[str], object]] = []

    def run(self, command, *, cwd=None, **_kwargs):
        self.calls.append((list(command), cwd))
        raise AssertionError("a denied registered store reached process execution")


@pytest.mark.usefixtures("store_grant")
def test_registered_http_denies_revoked_authority_before_dns_and_connection(
    client,
    admin_auth_headers,
):
    data = b"revoked HTTP bytes"
    address_resolver = FakeAddressResolver({"store.example": ["93.184.216.34"]})
    http_client = FakeSafeHttpClient((FakeHttpResponse(chunks=(data,)),))
    client.app.state.resolver_registry = ResolverRegistry(
        [
            HttpResolver(
                policy=OutboundHttpPolicy(address_resolver=address_resolver),
                client=http_client,
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Revoked HTTP authority project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="web",
        kind="http",
        root="https://store.example/base",
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="store",
        uri="store://web/nested/artifact.bin",
        store_name="web",
        locator="nested/artifact.bin",
        content_hash=sha256(data),
    )
    # The store was registered under a live grant; the operator revokes it at
    # the use-time boundary only, exactly as a running deployment would.
    install_use_time_store_authority(client.app, empty_registry())

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": dataset_id,
            "artifact_index": 0,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert body["returned_bytes"] == 0
    assert address_resolver.calls == []  # No DNS lookup.
    assert http_client.calls == []  # No connection.
    assert "store.example" not in response.text


@pytest.mark.usefixtures("store_grant")
def test_registered_rclone_denies_revoked_authority_before_subprocess(
    client,
    admin_auth_headers,
):
    data = b"revoked rclone bytes"
    process_spy = _ZeroCallProcessSpy()
    client.app.state.resolver_registry = ResolverRegistry(
        [
            RcloneResolver(
                executor=process_spy,
                remote_policy=rclone_policy("lab-onedrive"),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Revoked rclone authority project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="cloud",
        kind="onedrive",
        root="/experiments",
        credential_ref="lab-onedrive",
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="store",
        uri="store://cloud/nested/artifact.bin",
        store_name="cloud",
        locator="nested/artifact.bin",
        content_hash=sha256(data),
    )
    install_use_time_store_authority(client.app, empty_registry())

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": dataset_id,
            "artifact_index": 0,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert process_spy.calls == []  # No subprocess and no composed argv.
    assert "lab-onedrive" not in response.text
    assert "/experiments" not in response.text


@pytest.mark.usefixtures("store_grant")
def test_registered_git_denies_revoked_authority_before_cache_and_subprocess(
    client,
    admin_auth_headers,
    tmp_path,
):
    data = b"revoked git bytes"
    object_id = "b" * 40
    remote = "https://git.example/lab/repo.git"
    workdir = tmp_path / "git-workdir"
    workdir.mkdir()
    cache_root = workdir / "git-cache"
    process_spy = _ZeroCallProcessSpy()
    client.app.state.resolver_registry = ResolverRegistry(
        [
            GitResolver(
                executor=process_spy,
                cache_root=cache_root,
                remote_policy=GitRemotePolicy.from_config(remote),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Revoked git authority project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="analysis-repo",
        kind="git",
        root=remote,
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="store",
        uri=f"store://analysis-repo/src/model.py@{object_id}",
        store_name="analysis-repo",
        locator=f"src/model.py@{object_id}",
        content_hash=sha256(data),
    )
    install_use_time_store_authority(client.app, empty_registry())

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": dataset_id,
            "artifact_index": 0,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert process_spy.calls == []  # No subprocess and no working directory.
    assert not cache_root.exists()
    assert list(workdir.iterdir()) == []
    assert remote not in response.text


@pytest.mark.usefixtures("store_grant")
def test_registered_http_denies_authority_narrowed_to_another_boundary(
    client,
    admin_auth_headers,
):
    data = b"narrowed boundary bytes"
    address_resolver = FakeAddressResolver({"store.example": ["93.184.216.34"]})
    http_client = FakeSafeHttpClient((FakeHttpResponse(chunks=(data,)),))
    client.app.state.resolver_registry = ResolverRegistry(
        [
            HttpResolver(
                policy=OutboundHttpPolicy(address_resolver=address_resolver),
                client=http_client,
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Narrowed HTTP boundary project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="web",
        kind="http",
        root="https://store.example/base",
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="store",
        uri="store://web/nested/artifact.bin",
        store_name="web",
        locator="nested/artifact.bin",
        content_hash=sha256(data),
    )
    # The grant ID survives; the operator moved its boundary to another prefix,
    # so the persisted binding no longer matches the live snapshot.
    narrowed_registry = registry_from_grants(
        [
            grant_payload(
                scope=ProjectStoreScope(UUID(project_id)),
                definition=ValidatedDataStoreDefinition.create(
                    name="web",
                    kind=StoreKind.HTTP,
                    root="https://store.example/other",
                    endpoint=None,
                    credential_ref=None,
                ),
                capabilities=(
                    StoreCapability.BYTES_BY_PATH,
                    StoreCapability.BYTE_RANGE,
                ),
                grant_id=TEST_STORE_AUTHORITY_GRANT_ID,
            )
        ]
    )
    install_use_time_store_authority(client.app, narrowed_registry)

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": dataset_id,
            "artifact_index": 0,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert address_resolver.calls == []  # No DNS lookup.
    assert http_client.calls == []  # No connection.
    assert "store.example" not in response.text
