import base64

import pytest

from lab_tracker.artifact_resolution import (
    ArtifactResolver,
    ResolverRegistry,
    registry_from_env,
)
from tests.artifacts.routes.helpers import create_store
from tests.support.artifacts import create_dataset_with_artifact, install_local_registry, sha256
from tests.support.project_graph import create_project


@pytest.mark.usefixtures("store_grant")
def test_registered_store_gate_returns_before_drift_check(
    client,
    admin_auth_headers,
    tmp_path,
):
    recorded_hash = sha256(b"what was recorded at capture")
    artifact = tmp_path / "result.txt"
    artifact.write_bytes(b"actual bytes on disk")
    install_local_registry(client, tmp_path)

    project_id = client.post(
        "/projects", json={"name": "Drift project"}, headers=admin_auth_headers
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
        uri="store://local-results/result.txt",
        content_hash=recorded_hash,
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["expected_hash"] == recorded_hash
    assert body["observed_hash"] is None
    assert body["content_type"] is None
    assert body["size_bytes"] is None
    assert body["content_base64"] is None
    assert body["returned_bytes"] == 0
    assert body["truncated"] is False
    assert body["detail"] == "Store artifact could not be resolved."
    assert base64.b64encode(b"actual bytes on disk").decode("ascii") not in response.text


def test_resolve_endpoint_missing_index_is_404(client, admin_auth_headers, tmp_path):
    artifact = tmp_path / "result.txt"
    artifact.write_bytes(b"x")
    install_local_registry(client, tmp_path)

    project_id = client.post(
        "/projects", json={"name": "Index project"}, headers=admin_auth_headers
    ).json()["data"]["project_id"]
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        uri=artifact.as_uri(),
        content_hash=sha256(b"x"),
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id, "artifact_index": 5},
        headers=admin_auth_headers,
    )

    assert response.status_code == 404


def test_resolve_endpoint_rejects_unauthorized_caller(
    client, scoped_project_member, admin_auth_headers, tmp_path
):
    data = b"hidden project data"
    artifact = tmp_path / "secret.txt"
    artifact.write_bytes(data)
    install_local_registry(client, tmp_path)

    # Admin creates a dataset in a project the member cannot read.
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=scoped_project_member.hidden_project_id,
        uri=artifact.as_uri(),
        content_hash=sha256(data),
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=scoped_project_member.member_headers,
    )

    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "not_found",
            "message": "Dataset does not exist.",
            "issues": None,
        }
    }
    assert "content_base64" not in response.text


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize(
    "source, locator, selection",
    [
        ("local", "exp/x.txt", {}),
        ("store", "result.txt", {"artifact_index": 0}),
    ],
)
def test_unresolved_local_store_reveals_neither_path_nor_file_contents(
    client, admin_auth_headers, tmp_path, source, locator, selection
):
    data = b"object addressed relative to a store"
    path = tmp_path / locator
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    install_local_registry(client, tmp_path)
    project = create_project(client, admin_auth_headers)
    create_store(
        client, admin_auth_headers, project_id=project, name="lab-fs",
        kind="local_fs", root=str(tmp_path),
    )
    dataset = create_dataset_with_artifact(
        client, admin_auth_headers, project_id=project, source_system=source,
        uri=f"store://lab-fs/{locator}", content_hash=sha256(data),
    )
    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset, **selection},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["entity_type"] == "dataset"
    assert body["status"] == "unresolved"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://[redacted]"
    assert body["observed_hash"] is None
    assert body["content_base64"] is None
    assert body["detail"] == "Store artifact could not be resolved."
    assert locator not in response.text
    assert str(tmp_path) not in response.text


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_rejects_mismatched_structured_store_identity(
    client,
    admin_auth_headers,
    tmp_path,
):
    data = b"must not resolve through mismatched structured store fields"
    (tmp_path / "exp").mkdir()
    (tmp_path / "exp" / "x.txt").write_bytes(data)
    install_local_registry(client, tmp_path)

    project_id = client.post(
        "/projects", json={"name": "Field form project"}, headers=admin_auth_headers
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="lab-fs",
        kind="local_fs",
        root=str(tmp_path),
    )
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Field form?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "source_system": "store",
                        "uri": "store://wrong-store/exp/x.txt",
                        "content_hash": sha256(data),
                        "store_name": "lab-fs",
                        "locator": "exp/x.txt",
                    }
                ]
            },
        },
        headers=admin_auth_headers,
    ).json()["data"]["dataset_id"]

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert "wrong-store" not in response.text
    assert str(tmp_path) not in response.text


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_uses_matching_structured_store_identity(
    client,
    admin_auth_headers,
    tmp_path,
):
    data = b"resolved through canonical structured store fields"
    (tmp_path / "exp").mkdir()
    (tmp_path / "exp" / "x.txt").write_bytes(data)
    install_local_registry(client, tmp_path)

    project_id = client.post(
        "/projects", json={"name": "Matching field form project"}, headers=admin_auth_headers
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="lab-fs",
        kind="local_fs",
        root=str(tmp_path),
    )
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Canonical field form?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "source_system": "store",
                        "uri": "store://lab-fs/exp/x.txt",
                        "content_hash": sha256(data),
                        "store_name": "lab-fs",
                        "locator": "exp/x.txt",
                    }
                ]
            },
        },
        headers=admin_auth_headers,
    ).json()["data"]["dataset_id"]

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://[redacted]"
    assert body["content_base64"] is None
    assert body["detail"] == "Store artifact could not be resolved."


@pytest.mark.usefixtures("store_grant")
def test_local_store_locator_cannot_escape_registered_root_with_uri_or_fields(
    client,
    admin_auth_headers,
    tmp_path,
):
    global_root = tmp_path / "global"
    store_root = global_root / "registered"
    sibling_root = global_root / "sibling"
    store_root.mkdir(parents=True)
    sibling_root.mkdir()
    secret = sibling_root / "secret.bin"
    secret_bytes = b"sibling bytes outside the registered store"
    secret.write_bytes(secret_bytes)
    install_local_registry(client, global_root)

    project_id = client.post(
        "/projects",
        json={"name": "Registered store confinement project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="lab-fs",
        kind="local_fs",
        root=str(store_root),
    )
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can a store locator leave its registered root?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]["question_id"]

    references = (
        {
            "source_system": "store",
            "uri": "store://lab-fs/../sibling/secret.bin",
        },
        {
            "source_system": "store",
            "uri": "store://lab-fs/../sibling/secret.bin",
            "store_name": "lab-fs",
            "locator": "../sibling/secret.bin",
        },
    )
    for reference_fields in references:
        # The bogus-hash attempt would disclose an observed hash as DRIFTED in
        # the vulnerable implementation. Retrying that observed hash would then
        # return VERIFIED bytes. Both attempts must fail before filesystem I/O.
        for content_hash in (sha256(b"bogus"), sha256(secret_bytes)):
            dataset_response = client.post(
                "/datasets",
                json={
                    "project_id": project_id,
                    "primary_question_id": question_id,
                    "status": "committed",
                    "commit_manifest": {
                        "external_artifacts": [
                            {
                                **reference_fields,
                                "content_hash": content_hash,
                            }
                        ]
                    },
                },
                headers=admin_auth_headers,
            )
            assert dataset_response.status_code == 201, dataset_response.text
            dataset_id = dataset_response.json()["data"]["dataset_id"]

            response = client.post(
                "/external-artifacts/resolve",
                json={"entity_type": "dataset", "entity_id": dataset_id},
                headers=admin_auth_headers,
            )

            assert response.status_code == 200, response.text
            body = response.json()["data"]
            assert body["status"] == "unresolved"
            assert body["uri"] == "store://[redacted]"
            assert body["observed_hash"] is None
            assert body["content_base64"] is None
            assert body["returned_bytes"] == 0
            assert "secret.bin" not in response.text
            assert str(global_root) not in response.text


@pytest.mark.usefixtures("store_grant")
def test_malformed_store_uri_matrix_never_reaches_resolver(
    client,
    admin_auth_headers,
    tmp_path,
):
    project_id = client.post(
        "/projects",
        json={"name": "Malformed store URI project"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="lab-fs",
        kind="local_fs",
        root=str(tmp_path),
    )
    # An invalid reference must materialize to a static result. It still crosses
    # the registry boundary, but must return without touching any resolver.
    class UnexpectedResolver(ArtifactResolver):
        def can_resolve(self, ref):
            raise AssertionError("precomputed failure reached resolver selection")

        def resolve(self, ref, *, max_bytes, byte_range):
            raise AssertionError("precomputed failure reached resolver I/O")

    client.app.state.resolver_registry = ResolverRegistry([UnexpectedResolver()])
    malformed_cases = (
        "store://lab-fs//absolute-alias.txt",
        "store://lab-fs/../sibling.txt",
        "store://lab-fs/path.txt?download=1",
        "store://lab-fs/path.txt#fragment",
        "store://user@lab-fs/path.txt",
        "store://lab-fs/%2e%2e/sibling.txt",
        "store://lab-fs/%70ath.txt",
    )

    for index, uri in enumerate(malformed_cases):
        dataset_id = create_dataset_with_artifact(
            client,
            admin_auth_headers,
            project_id=project_id,
            uri=uri,
            content_hash=sha256(f"invalid-{index}".encode()),
            source_system="store",
        )

        response = client.post(
            "/external-artifacts/resolve",
            json={"entity_type": "dataset", "entity_id": dataset_id},
            headers=admin_auth_headers,
        )

        assert response.status_code == 200, response.text
        body = response.json()["data"]
        assert body["status"] == "unresolved"
        assert body["uri"] == "store://[redacted]"
        assert body["detail"] == "Store artifact could not be resolved."
        assert body["content_base64"] is None


def test_resolve_endpoint_unknown_store_is_unresolved(client, admin_auth_headers, tmp_path):
    install_local_registry(client, tmp_path)
    project_id = client.post(
        "/projects", json={"name": "Missing store project"}, headers=admin_auth_headers
    ).json()["data"]["project_id"]
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        uri="store://nonexistent/x.txt",
        content_hash=sha256(b"x"),
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert "nonexistent" not in response.text
    assert body["content_base64"] is None
    assert body["returned_bytes"] == 0


@pytest.mark.usefixtures("store_grant")
def test_resolve_endpoint_denies_registered_local_store_without_configured_roots(
    client,
    admin_auth_headers,
    tmp_path,
    monkeypatch,
):
    data = b"unconfigured"
    artifact = tmp_path / "result.txt"
    artifact.write_bytes(data)
    monkeypatch.delenv("LAB_TRACKER_RESOLVER_ALLOWED_ROOTS", raising=False)
    client.app.state.resolver_registry = registry_from_env()

    project_id = client.post(
        "/projects", json={"name": "Default-deny project"}, headers=admin_auth_headers
    ).json()["data"]["project_id"]
    create_store(
        client,
        admin_auth_headers,
        project_id=project_id,
        name="unconfigured-local",
        kind="local_fs",
        root=str(tmp_path),
    )
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        uri="store://unconfigured-local/result.txt",
        content_hash=sha256(data),
        source_system="store",
        store_name="unconfigured-local",
        locator="result.txt",
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["status"] == "unresolved"
    assert body["uri"] == "store://[redacted]"
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert body["returned_bytes"] == 0
