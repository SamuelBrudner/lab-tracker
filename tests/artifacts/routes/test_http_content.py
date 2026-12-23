import base64
from uuid import UUID

import pytest

from lab_tracker.artifact_resolution import (
    HttpResolver,
    ResolverRegistry,
)
from lab_tracker.data_store_definition import ValidatedDataStoreDefinition
from lab_tracker.models import StoreCapability, StoreKind
from lab_tracker.outbound_http import OutboundHttpPolicy
from lab_tracker.store_authority_registry import ProjectStoreScope
from tests.artifacts.routes.helpers import create_remote_store
from tests.support.api import (
    TEST_STORE_AUTHORITY_GRANT_ID,
)
from tests.support.artifacts import (
    create_dataset_with_artifact,
    create_dataset_with_artifacts,
    sha256,
)
from tests.support.http import (
    FakeAddressResolver,
    FakeHttpResponse,
    FakeSafeHttpClient,
)
from tests.support.mcp import call_data_tool
from tests.support.store_authority import (
    ExplodingSnapshotProvider,
    grant_payload,
    registry_from_grants,
)


@pytest.mark.usefixtures("store_grant")
def test_registered_http_without_range_capability_denies_a_ranged_request(
    client,
    admin_auth_headers,
):
    data = b"0123456789"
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
        json={"name": "Undeclared range capability project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="web",
        kind="http",
        root="https://store.example/base",
        capabilities=["bytes_by_path"],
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
    # An undeclared operation is refused before the authority snapshot is even
    # captured, so this provider must never run.
    client.app.state.store_authority_snapshot_provider = ExplodingSnapshotProvider()

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": dataset_id,
            "artifact_index": 0,
            "byte_start": 2,
            "byte_end": 9,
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
    assert body["truncated"] is False
    assert address_resolver.calls == []  # No DNS lookup.
    assert http_client.calls == []  # No connection.
    assert "store.example" not in response.text


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize("kind", ["dataset", "analysis", "claim"])
def test_registered_http_without_range_capability_serves_the_selected_whole_file(
    client,
    admin_auth_headers,
    kind,
):
    data = b"0123456789"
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
        json={"name": "Declared path capability project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store = create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="web",
        kind="http",
        root="https://store.example/base",
        capabilities=["bytes_by_path"],
    )
    assert store["capabilities"] == ["bytes_by_path"]
    files = [
        {
            "source_system": "store",
            "uri": f"store://web/{path}",
            "store_name": "web",
            "locator": path,
            "content_hash": sha256(content),
        }
        for path, content in (("first.bin", b"first file"), ("nested/artifact.bin", data))
    ]
    if kind == "dataset":
        entity_id = create_dataset_with_artifacts(client, admin_auth_headers, project_id, files)
    elif kind == "analysis":
        dataset_id = create_dataset_with_artifacts(
            client, admin_auth_headers, project_id, files[:1]
        )
        analysis = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": "method",
                "code_version": "code",
                "external_artifacts": files,
            },
            headers=admin_auth_headers,
        )
        assert analysis.status_code == 201, analysis.text
        entity_id = analysis.json()["data"]["analysis_id"]
    else:
        claim = client.post(
            "/claims",
            json={
                "project_id": project_id,
                "statement": "Finding",
                "confidence": 80,
                "external_citations": files,
            },
            headers=admin_auth_headers,
        )
        assert claim.status_code == 201, claim.text
        entity_id = claim.json()["data"]["claim_id"]

    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": kind,
            "entity_id": entity_id,
            "artifact_index": 1,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert (body["entity_type"], body["entity_id"], body["artifact_index"]) == (kind, entity_id, 1)
    assert body["status"] == "verified"
    assert body["uri"] == "store://web/nested/artifact.bin"
    assert body["expected_hash"] == sha256(data)
    assert body["observed_hash"] == sha256(data)
    assert body["returned_bytes"] == len(data)
    assert base64.b64decode(body["content_base64"]) == data
    assert address_resolver.calls == [("store.example", 443)]
    assert http_client.calls[0][1].absolute_url == (
        "https://store.example/base/nested/artifact.bin"
    )


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize("byte_end,max_bytes", [(9, 3), (5, 8)], ids=["byte-cap", "range-end"])
@pytest.mark.parametrize("via_mcp", [False, True], ids=["http", "mcp"])
def test_registered_http_with_range_capability_serves_a_ranged_request(
    client,
    admin_auth_headers,
    via_mcp,
    byte_end,
    max_bytes,
):
    data = b"0123456789"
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
        json={"name": "Declared range capability project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store = create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="web",
        kind="http",
        root="https://store.example/base",
        capabilities=["bytes_by_path", "byte_range"],
    )
    assert store["capabilities"] == ["bytes_by_path", "byte_range"]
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

    bounds = {
        "entity_type": "dataset",
        "entity_id": dataset_id,
        "artifact_index": 0,
        "max_bytes": max_bytes,
        "byte_start": 2,
        "byte_end": byte_end,
    }
    if via_mcp:
        body = call_data_tool(
            client, admin_auth_headers, "lab_tracker_resolve_artifact", **bounds
        )["data"]
    else:
        response = client.post(
            "/external-artifacts/resolve", json=bounds, headers=admin_auth_headers
        )
        assert response.status_code == 200, response.text
        body = response.json()["data"]

    assert body["status"] == "verified"
    assert body["uri"] == "store://web/nested/artifact.bin"
    assert body["observed_hash"] == sha256(data)
    assert body["size_bytes"] == len(data)
    assert body["returned_bytes"] == 3
    assert body["truncated"] is True
    assert base64.b64decode(body["content_base64"]) == b"234"
    assert address_resolver.calls == [("store.example", 443)]
    assert http_client.calls[0][1].absolute_url == (
        "https://store.example/base/nested/artifact.bin"
    )


@pytest.mark.usefixtures("store_grant")
def test_registered_http_reports_drift_against_the_recorded_hash(
    client,
    admin_auth_headers,
):
    recorded_hash = sha256(b"what was recorded at capture")
    served = b"actual bytes behind the prefix"
    address_resolver = FakeAddressResolver({"store.example": ["93.184.216.34"]})
    http_client = FakeSafeHttpClient((FakeHttpResponse(chunks=(served,)),))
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
        json={"name": "Registered drift project"},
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
        content_hash=recorded_hash,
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
    assert body["status"] == "drifted"
    assert body["uri"] == "store://web/nested/artifact.bin"
    assert body["expected_hash"] == recorded_hash
    assert body["observed_hash"] == sha256(served)
    assert body["size_bytes"] == len(served)
    assert body["content_base64"] is None
    assert body["returned_bytes"] == 0
    assert body["truncated"] is False
    assert body["detail"] == "Recomputed hash does not match content_hash."
    assert base64.b64encode(served).decode("ascii") not in response.text
    assert address_resolver.calls == [("store.example", 443)]


@pytest.mark.usefixtures("store_grant")
def test_registered_http_resolution_never_exposes_its_sealed_binding_identity(
    client,
    admin_auth_headers,
):
    data = b"sealed identity bytes"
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
        json={"name": "Sealed identity project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    store = create_remote_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="web",
        kind="http",
        root="https://store.example/base",
    )
    # The sealed values are whatever a real registry minted for this exact
    # binding, never a literal this test invented.
    definition = ValidatedDataStoreDefinition.create(
        name=store["name"],
        kind=StoreKind(store["kind"]),
        root=store["root"],
        endpoint=None,
        credential_ref=None,
    )
    capabilities = tuple(
        StoreCapability(capability) for capability in store["capabilities"]
    )
    registry = registry_from_grants(
        [
            grant_payload(
                scope=ProjectStoreScope(UUID(project_id)),
                definition=definition,
                capabilities=capabilities,
                grant_id=TEST_STORE_AUTHORITY_GRANT_ID,
            )
        ]
    )
    proof = registry.authorize(
        grant_id=TEST_STORE_AUTHORITY_GRANT_ID,
        scope=ProjectStoreScope(UUID(project_id)),
        candidate=definition,
        capabilities=capabilities,
    )
    assert proof is not None
    assert store["authority_grant_fingerprint"] == proof.fingerprint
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
    assert response.json()["data"]["status"] == "verified"
    headers = "\n".join(f"{name}: {value}" for name, value in response.headers.items())
    for sealed in (proof.grant_id, proof.fingerprint):
        assert sealed not in response.text
        assert sealed not in headers
    assert "sag-v1-sha256" not in response.text
    assert "sag-v1-sha256" not in headers
