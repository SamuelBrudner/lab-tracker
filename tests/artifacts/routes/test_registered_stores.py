import base64
from pathlib import Path

import pytest

from lab_tracker.artifact_resolution import (
    GitCompleted,
    GitResolver,
    HttpResolver,
    RcloneCompleted,
    RcloneResolver,
    ResolverRegistry,
)
from lab_tracker.db_models import DataStoreModel
from lab_tracker.git_remote_policy import GitRemotePolicy
from lab_tracker.outbound_http import OutboundHttpPolicy
from tests.artifacts.routes.helpers import create_store, rclone_policy
from tests.support.api import (
    TEST_STORE_AUTHORITY_GRANT_ID,
)
from tests.support.artifacts import create_dataset_with_artifact, install_local_registry, sha256
from tests.support.http import (
    FakeAddressResolver,
    FakeHttpResponse,
    FakeSafeHttpClient,
)


@pytest.mark.usefixtures("store_grant")
def test_registered_http_revalidates_authority_before_dns_and_stream_work(
    client,
    admin_auth_headers,
):
    data = b"ordered registered bytes"
    events: list[str] = []
    response = FakeHttpResponse(
        chunks=(data,),
        on_chunk=lambda _index: events.append("stream"),
    )
    http_client = FakeSafeHttpClient((response,))
    address_resolver = FakeAddressResolver(
        {"slow.example": ["93.184.216.34"]}
    )

    class _OrderedAddressResolver:
        """Ordering spy that satisfies the outbound AddressResolver protocol."""

        def resolve(self, hostname, port, *, deadline=None):
            events.append("dns")
            return address_resolver.resolve(hostname, port, deadline=deadline)

    ordered_address_resolver = _OrderedAddressResolver()

    client.app.state.resolver_registry = ResolverRegistry(
        [
            HttpResolver(
                policy=OutboundHttpPolicy(
                    address_resolver=ordered_address_resolver
                ),
                client=http_client,
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Deadline cleanup project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="slow-store",
        kind="http",
        root="https://slow.example",
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="store",
        uri="store://slow-store/private-result.bin",
        content_hash=sha256(data),
    )
    original_provider = client.app.state.store_authority_snapshot_provider

    def ordered_authority_provider():
        events.append("authority")
        return original_provider()

    client.app.state.store_authority_snapshot_provider = ordered_authority_provider

    resolve_response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert resolve_response.status_code == 200, resolve_response.text
    body = resolve_response.json()["data"]
    assert body["status"] == "verified"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://slow-store/private-result.bin"
    assert body["expected_hash"] == sha256(data)
    assert body["observed_hash"] == sha256(data)
    assert body["detail"] is None
    assert body["returned_bytes"] == len(data)
    assert base64.b64decode(body["content_base64"]) == data
    assert data.decode() not in resolve_response.text
    assert "slow.example" not in resolve_response.text
    assert events == ["authority", "dns", "stream"]
    assert address_resolver.calls == [("slow.example", 443)]
    assert http_client.calls[0][1].absolute_url == (
        "https://slow.example/private-result.bin"
    )
    assert response.iterated_chunks == 1
    assert response.closed is True


def test_dataset_write_rejects_malformed_http_uri_without_server_error(
    client,
    admin_auth_headers,
):
    project_id = client.post(
        "/projects",
        json={"name": "Malformed HTTP target"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can malformed references be stored?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]["question_id"]
    response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "source_system": "http",
                        "uri": "https://[::1",
                        "content_hash": sha256(b"x"),
                    }
                ]
            },
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 422, response.text
    assert "well-formed IRI" in response.json()["error"]["message"]


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_caps_a_requested_range(client, admin_auth_headers, tmp_path):
    data = b"0123456789"
    artifact = tmp_path / "ranged-result.bin"
    artifact.write_bytes(data)
    install_local_registry(client, tmp_path)

    project_id = client.post(
        "/projects",
        json={"name": "Capped range project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="local-results",
        kind="local_fs",
        root=str(tmp_path),
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="store",
        uri="store://local-results/ranged-result.bin",
        content_hash=sha256(data),
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": dataset_id,
            "max_bytes": 3,
            "byte_start": 2,
            "byte_end": 9,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["observed_hash"] is None
    assert body["size_bytes"] is None
    assert body["returned_bytes"] == 0
    assert body["truncated"] is False
    assert body["content_base64"] is None
    assert body["detail"] == "Store artifact could not be resolved."


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_uses_registered_http_store_prefix_and_logical_identity(
    client,
    admin_auth_headers,
):
    data = b"registered HTTP bytes"
    address_resolver = FakeAddressResolver(
        {"store.example": ["93.184.216.34"]}
    )
    http_client = FakeSafeHttpClient(
        (FakeHttpResponse(chunks=(data,)),)
    )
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
        json={"name": "Registered HTTP resolve project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store_response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "web",
            "kind": "http",
            "root": "https://store.example/base",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert store_response.status_code == 201, store_response.text
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="legacy-http",
        uri="store://web/nested/artifact.bin",
        store_name="web",
        locator="nested/artifact.bin",
        content_hash=sha256(data),
    )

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
    assert body["status"] == "verified"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://web/nested/artifact.bin"
    assert body["expected_hash"] == sha256(data)
    assert body["observed_hash"] == sha256(data)
    assert body["size_bytes"] == len(data)
    assert body["returned_bytes"] == len(data)
    assert body["detail"] is None
    assert base64.b64decode(body["content_base64"]) == data
    assert address_resolver.calls == [("store.example", 443)]
    assert http_client.calls[0][1].absolute_url == (
        "https://store.example/base/nested/artifact.bin"
    )


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_uses_registered_rclone_root_and_logical_identity(
    client,
    admin_auth_headers,
):
    data = b"registered rclone bytes"
    calls: list[list[str]] = []

    def runner(args: list[str]) -> RcloneCompleted:
        calls.append(args)
        if args[0] == "size":
            return RcloneCompleted(
                returncode=0,
                stdout=f'{{"count":1,"bytes":{len(data)}}}'.encode(),
                stderr=b"",
            )
        if args[0] == "cat":
            return RcloneCompleted(returncode=0, stdout=data, stderr=b"")
        raise AssertionError(f"unexpected rclone args: {args}")

    client.app.state.resolver_registry = ResolverRegistry(
        [
            RcloneResolver(
                runner=runner,
                remote_policy=rclone_policy("lab-onedrive"),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Registered rclone resolve project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store_response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "cloud",
            "kind": "onedrive",
            "root": "/experiments",
            "credential_ref": "lab-onedrive",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert store_response.status_code == 201, store_response.text
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="legacy-rclone",
        uri="store://cloud/nested/artifact.bin",
        store_name="cloud",
        locator="nested/artifact.bin",
        content_hash=sha256(data),
    )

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
    assert body["status"] == "verified"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://cloud/nested/artifact.bin"
    assert body["expected_hash"] == sha256(data)
    assert body["observed_hash"] == sha256(data)
    assert body["size_bytes"] == len(data)
    assert body["returned_bytes"] == len(data)
    assert body["detail"] is None
    assert base64.b64decode(body["content_base64"]) == data
    assert calls == [
        ["size", "--json", "lab-onedrive:/experiments/nested/artifact.bin"],
        ["cat", "lab-onedrive:/experiments/nested/artifact.bin"],
    ]
    assert "lab-onedrive" not in response.text
    assert "/experiments" not in response.text


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize(
    (
        "case_name",
        "uri",
        "legacy_root",
        "legacy_credential_ref",
        "forbidden_values",
    ),
    (
        (
            "encoded traversal",
            "store://cloud/nested/%2e%2e/encoded-traversal-secret.bin",
            None,
            None,
            (
                "encoded-traversal-secret",
                "configured-root-secret",
                "configured-remote-secret",
            ),
        ),
        (
            "invalid registered root",
            "store://cloud/nested/artifact.bin",
            "../invalid-root-secret",
            None,
            (
                "configured-root-secret",
                "invalid-root-secret",
                "configured-remote-secret",
            ),
        ),
        (
            "invalid registered remote",
            "store://cloud/nested/artifact.bin",
            None,
            ":s3,env_auth=invalid-remote-secret",
            ("configured-root-secret", "invalid-remote-secret", "env_auth"),
        ),
    ),
)
def test_resolve_endpoint_rejects_invalid_registered_rclone_targets_before_process_work(
    client,
    admin_auth_headers,
    case_name: str,
    uri: str,
    legacy_root: str | None,
    legacy_credential_ref: str | None,
    forbidden_values: tuple[str, ...],
):
    class ZeroCallProcessSpy:
        def __init__(self):
            self.calls: list[tuple[list[str], object]] = []

        def run(self, command, *, cwd=None, **_kwargs):
            self.calls.append((list(command), cwd))
            raise AssertionError("invalid registered target reached process execution")

    process_spy = ZeroCallProcessSpy()
    client.app.state.resolver_registry = ResolverRegistry(
        [
            RcloneResolver(
                executor=process_spy,
                remote_policy=rclone_policy("configured-remote-secret"),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": f"Rejected rclone target: {case_name}"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store_response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "cloud",
            "kind": "rclone",
            "root": "/configured-root-secret",
            "credential_ref": "configured-remote-secret",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert store_response.status_code == 201, store_response.text
    store_id = store_response.json()["data"]["store_id"]
    if legacy_root is not None or legacy_credential_ref is not None:
        with client.app.state.db_session_factory() as session:
            store = session.get(DataStoreModel, store_id)
            assert store is not None
            if legacy_root is not None:
                store.root = legacy_root
            if legacy_credential_ref is not None:
                store.credential_ref = legacy_credential_ref
            session.commit()
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="legacy-rclone",
        uri=uri,
        content_hash=sha256(b"unreachable"),
    )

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
    assert body["source_system"] == "store"
    assert body["uri"] == "store://[redacted]"
    assert body["content_base64"] is None
    assert process_spy.calls == []  # No subprocess invocation or cwd selection.
    assert all(value not in response.text for value in forbidden_values)


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_uses_registered_git_pin_and_logical_identity(
    client,
    admin_auth_headers,
    tmp_path,
):
    data = b"registered git bytes"
    object_id = "a" * 40
    remote = "https://git.example/lab/repo.git"
    calls: list[list[str]] = []

    def runner(args: list[str]) -> GitCompleted:
        calls.append(args)
        command = next(
            candidate
            for candidate in ("init", "ls-remote", "fetch", "cat-file")
            if candidate in args
        )
        command_index = args.index(command)
        tail = args[command_index:]
        if command == "init":
            assert tail == ["init", "-q", "--object-format=sha1"]
            return GitCompleted(0, b"", b"")
        if command == "ls-remote":
            assert tail == ["ls-remote", "--get-url", "--", remote]
            return GitCompleted(0, f"{remote}\n".encode(), b"")
        if command == "fetch":
            assert tail == [
                "fetch",
                "--quiet",
                "--no-tags",
                "--depth",
                "1",
                "--",
                remote,
                object_id,
            ]
            return GitCompleted(0, b"", b"")
        if tail == ["cat-file", "-s", f"{object_id}:src/model.py"]:
            return GitCompleted(0, str(len(data)).encode(), b"")
        assert tail == ["cat-file", "blob", f"{object_id}:src/model.py"]
        return GitCompleted(0, data, b"")

    cache_root = tmp_path / "git-cache"
    client.app.state.resolver_registry = ResolverRegistry(
        [
            GitResolver(
                runner=runner,
                cache_root=cache_root,
                remote_policy=GitRemotePolicy.from_config(remote),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Registered git resolve project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store_response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "analysis-repo",
            "kind": "git",
            "root": remote,
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert store_response.status_code == 201, store_response.text
    logical_uri = f"store://analysis-repo/src/model.py@{object_id}"
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="legacy-git",
        uri=logical_uri,
        store_name="analysis-repo",
        locator=f"src/model.py@{object_id}",
        content_hash=sha256(data),
    )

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
    assert body["status"] == "verified"
    assert body["source_system"] == "store"
    assert body["uri"] == logical_uri
    assert body["expected_hash"] == sha256(data)
    assert body["observed_hash"] == sha256(data)
    assert body["size_bytes"] == len(data)
    assert body["returned_bytes"] == len(data)
    assert body["detail"] is None
    assert base64.b64decode(body["content_base64"]) == data
    assert len(calls) == 5
    cache_dirs = {args[args.index("-C") + 1] for args in calls}
    assert len(cache_dirs) == 1
    cache_dir = Path(next(iter(cache_dirs)))
    assert cache_dir.parent == cache_root
    assert cache_dir.name.startswith("sha1-")
    assert remote not in response.text


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize(
    ("case_name", "uri", "legacy_root", "forbidden_values"),
    (
        (
            "mutable revision",
            "store://analysis-repo/src/model.py@HEAD",
            None,
            ("HEAD", "configured-repo-secret"),
        ),
        (
            "encoded traversal",
            f"store://analysis-repo/src/%2e%2e/encoded-secret.py@{'a' * 40}",
            None,
            ("encoded-secret", "configured-repo-secret"),
        ),
        (
            "invalid legacy remote",
            f"store://analysis-repo/src/model.py@{'a' * 40}",
            "../invalid-legacy-remote-secret",
            ("invalid-legacy-remote-secret", "configured-repo-secret"),
        ),
    ),
)
def test_resolve_endpoint_rejects_invalid_registered_git_targets_before_cache_or_process(
    client,
    admin_auth_headers,
    tmp_path,
    case_name: str,
    uri: str,
    legacy_root: str | None,
    forbidden_values: tuple[str, ...],
):
    class ZeroCallProcessSpy:
        def __init__(self):
            self.calls: list[tuple[list[str], object]] = []

        def run(self, command, *, cwd=None, **_kwargs):
            self.calls.append((list(command), cwd))
            raise AssertionError("invalid registered Git target reached a process")

    valid_remote = "https://git.example/configured-repo-secret.git"
    cache_root = tmp_path / f"git-cache-{case_name}"
    process_spy = ZeroCallProcessSpy()
    client.app.state.resolver_registry = ResolverRegistry(
        [
            GitResolver(
                executor=process_spy,
                cache_root=cache_root,
                remote_policy=GitRemotePolicy.from_config(valid_remote),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": f"Rejected Git target: {case_name}"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store_response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "analysis-repo",
            "kind": "git",
            "root": valid_remote,
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert store_response.status_code == 201, store_response.text
    if legacy_root is not None:
        store_id = store_response.json()["data"]["store_id"]
        with client.app.state.db_session_factory() as session:
            store = session.get(DataStoreModel, store_id)
            assert store is not None
            store.root = legacy_root
            session.commit()
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="legacy-git",
        uri=uri,
        content_hash=sha256(b"unreachable"),
    )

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
    assert body["source_system"] == "store"
    assert body["uri"] == "store://[redacted]"
    assert body["content_base64"] is None
    assert process_spy.calls == []
    assert not cache_root.exists()
    assert all(value not in response.text for value in forbidden_values)
