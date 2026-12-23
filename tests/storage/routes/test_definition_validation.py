from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

import lab_tracker.routes.errors as route_errors
from lab_tracker.data_store_definition import (
    DATA_STORE_CREDENTIAL_REF_MAX_LENGTH,
    DATA_STORE_ENDPOINT_MAX_LENGTH,
    DATA_STORE_NAME_MAX_LENGTH,
    DATA_STORE_ROOT_MAX_LENGTH,
)
from lab_tracker.models import StoreCapability
from tests.storage.routes.helpers import create_project, store_payload
from tests.support.api import TEST_STORE_AUTHORITY_GRANT_ID
from tests.support.artifacts import create_dataset_with_artifact, install_local_registry, sha256


def test_data_store_create_openapi_publishes_storage_bounds(client):
    openapi = client.get("/openapi.json").json()
    create_schema = openapi["components"]["schemas"]["DataStoreCreate"]
    schema = create_schema["properties"]

    assert schema["name"]["maxLength"] == DATA_STORE_NAME_MAX_LENGTH
    assert schema["root"]["maxLength"] == DATA_STORE_ROOT_MAX_LENGTH
    assert next(
        item["maxItems"]
        for item in schema["capabilities"]["anyOf"]
        if "maxItems" in item
    ) == len(StoreCapability)
    assert next(
        item["maxLength"]
        for item in schema["authority_grant_id"]["anyOf"]
        if "maxLength" in item
    ) == 128
    assert "authority_grant_id" not in create_schema.get("required", [])
    assert "authority_grant_fingerprint" not in schema
    assert next(
        item["maxLength"]
        for item in schema["endpoint"]["anyOf"]
        if "maxLength" in item
    ) == DATA_STORE_ENDPOINT_MAX_LENGTH
    assert next(
        item["maxLength"]
        for item in schema["credential_ref"]["anyOf"]
        if "maxLength" in item
    ) == DATA_STORE_CREDENTIAL_REF_MAX_LENGTH
    response_schema = openapi["components"]["schemas"]["DataStore"]["properties"]
    assert "authority_grant_id" in response_schema
    assert "authority_grant_fingerprint" in response_schema


def test_request_validation_logging_never_records_oversized_store_secret(
    client,
    admin_auth_headers,
    monkeypatch,
):
    project_id = create_project(client, admin_auth_headers, "Schema-bound store")
    secret = "request-validation-secret-must-not-leak"
    oversized_root = (
        f"https://files.example/{secret}/"
        + "x" * DATA_STORE_ROOT_MAX_LENGTH
    )
    warnings: list[str] = []

    def record_warning(message, *args):
        warnings.append(message % args)

    monkeypatch.setattr(route_errors._logger, "warning", record_warning)
    response = client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name="bounded-http",
            kind="http",
            root=oversized_root,
            credential_ref=None,
        ),
        headers=admin_auth_headers,
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "request_validation_error"
    assert secret not in response.text
    assert warnings == [
        "Handled HTTP error: method=POST path=/data-stores status_code=422 "
        "code=request_validation_error detail=Request validation failed."
    ]
    assert secret not in warnings[0]
    assert oversized_root not in warnings[0]


def test_create_data_store_authorizes_before_semantic_definition_validation(
    client,
    scoped_project_member,
    caplog,
):
    secret = "unauthorized-definition-secret-must-not-leak"
    with caplog.at_level(logging.WARNING, logger="lab_tracker.routes.errors"):
        response = client.post(
            "/data-stores",
            json={
                "project_id": scoped_project_member.visible_project_id,
                "name": " padded-name ",
                "kind": "http",
                "root": f"https://operator:{secret}@files.example/private",
            },
            headers=scoped_project_member.member_headers,
        )

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"
    assert secret not in response.text
    assert secret not in caplog.text


@pytest.mark.usefixtures("store_grant")
def test_semantic_validation_precedes_duplicate_lookup_and_redacts_secret(
    client,
    admin_auth_headers,
    caplog,
):
    project_id = create_project(client, admin_auth_headers, "Validation order")
    created = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "remote-http",
            "kind": "http",
            "root": "https://files.example/base",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert created.status_code == 201, created.text
    secret = "duplicate-validation-secret-must-not-leak"

    with caplog.at_level(logging.WARNING, logger="lab_tracker.routes.errors"):
        rejected = client.post(
            "/data-stores",
            json={
                "project_id": project_id,
                "name": "remote-http",
                "kind": "http",
                "root": f"https://operator:{secret}@files.example/private",
            },
            headers=admin_auth_headers,
        )

    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "validation_error"
    assert secret not in rejected.text
    assert secret not in caplog.text
    listed = client.get(
        "/data-stores",
        params={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert [item["store_id"] for item in listed.json()["data"]] == [
        created.json()["data"]["store_id"]
    ]


@pytest.mark.usefixtures("store_grant")
def test_supported_remote_definitions_round_trip_canonically(
    client,
    admin_auth_headers,
):
    project_id = create_project(client, admin_auth_headers, "Canonical stores")
    definitions = (
        (
            {
                "name": "remote-http",
                "kind": "http",
                "root": "HTTPS://Files.Example:443/base",
            },
            {
                "name": "remote-http",
                "kind": "http",
                "root": "https://files.example/base/",
                "endpoint": None,
                "credential_ref": None,
            },
        ),
        (
            {
                "name": "relative archive",
                "kind": "rclone",
                "root": "experiments/current",
                "credential_ref": "approved remote",
            },
            {
                "name": "relative archive",
                "kind": "rclone",
                "root": "experiments/current",
                "endpoint": None,
                "credential_ref": "approved remote",
            },
        ),
        (
            {
                "name": "rooted-archive",
                "kind": "onedrive",
                "root": "/experiments/current",
                "credential_ref": "lab-onedrive",
            },
            {
                "name": "rooted-archive",
                "kind": "onedrive",
                "root": "/experiments/current",
                "endpoint": None,
                "credential_ref": "lab-onedrive",
            },
        ),
        (
            {
                "name": "analysis-repository",
                "kind": "git",
                "root": "HTTPS://Git.Example:443/lab/repository.git",
            },
            {
                "name": "analysis-repository",
                "kind": "git",
                "root": "https://git.example/lab/repository.git",
                "endpoint": None,
                "credential_ref": None,
            },
        ),
    )

    for submitted, expected in definitions:
        response = client.post(
            "/data-stores",
            json={
                "project_id": project_id,
                "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
                **submitted,
            },
            headers=admin_auth_headers,
        )

        assert response.status_code == 201, response.text
        body = response.json()["data"]
        assert {
            field: body[field]
            for field in ("name", "kind", "root", "endpoint", "credential_ref")
        } == expected


@pytest.mark.parametrize("endpoint", ("", " ", "https://dead.example/"))
def test_present_endpoint_is_rejected_without_truthiness_collapse(
    client,
    admin_auth_headers,
    endpoint,
):
    project_id = create_project(
        client,
        admin_auth_headers,
        f"Present endpoint {endpoint!r}",
    )

    response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "remote-http",
            "kind": "http",
            "root": "https://files.example/base",
            "endpoint": endpoint,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"] == {
        "code": "validation_error",
        "message": "Data store endpoint is not allowed.",
        "issues": None,
    }


@pytest.mark.parametrize(
    ("kind", "root"),
    (
        ("http", "https://files.example/base"),
        ("rclone", "/archive"),
        ("git", "https://git.example/lab/repository.git"),
    ),
)
def test_blank_present_credential_reference_is_rejected(
    client,
    admin_auth_headers,
    kind,
    root,
):
    project_id = create_project(
        client,
        admin_auth_headers,
        f"Blank credential {kind}",
    )

    response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": f"blank-{kind}",
            "kind": kind,
            "root": root,
            "credential_ref": "",
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


def test_create_local_fs_store_rejects_non_absolute_roots_before_persistence(
    client,
    admin_auth_headers,
):
    project_id = create_project(client, admin_auth_headers, "Invalid local roots")
    invalid_roots = (
        "relative/path",
        "../sibling",
        "~/expanded-by-host",
        "C:drive-relative",
        r"\\server\share",
        r"\\?\C:\device-path",
        " /whitespace-repaired-root ",
        f"{os.path.abspath('data')}\x85c1-control",
    )

    for index, root in enumerate(invalid_roots):
        name = f"invalid-local-{index}"
        response = client.post(
            "/data-stores",
            json=store_payload(
                project_id,
                name=name,
                kind="local_fs",
                root=root,
                is_default=False,
            ),
            headers=admin_auth_headers,
        )

        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_error"
        assert root not in response.text

    listed = client.get(
        "/data-stores",
        params={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"] == []


@pytest.mark.parametrize(
    "name",
    (
        "has space",
        "-leading",
        ".leading",
        "_leading",
        "unicode-é",
        "a" * 64,
        " valid",
        "valid ",
    ),
)
def test_create_data_store_rejects_noncanonical_names_without_persistence(
    client,
    admin_auth_headers,
    tmp_path,
    name,
):
    project_id = create_project(client, admin_auth_headers, f"Invalid store {name!r}")

    response = client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name=name,
            kind="local_fs",
            root=str(tmp_path),
            is_default=False,
        ),
        headers=admin_auth_headers,
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    assert name not in response.text
    listed = client.get(
        "/data-stores",
        params={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"] == []


@pytest.mark.usefixtures("store_grant")
def test_remote_store_preserves_supported_interior_spaces_without_stripping(
    client,
    admin_auth_headers,
):
    project_id = create_project(client, admin_auth_headers, "Remote root semantics")

    response = client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name="legacy remote",
            kind="onedrive",
            root="experiments/current",
            is_default=False,
        ),
        headers=admin_auth_headers,
    )

    assert response.status_code == 201, response.text
    assert response.json()["data"]["name"] == "legacy remote"
    assert response.json()["data"]["root"] == "experiments/current"


@pytest.mark.usefixtures("store_grant")
@pytest.mark.skipif(os.name == "nt", reason="Windows aliases trailing root spaces")
def test_local_root_is_persisted_exactly_without_whitespace_repair(
    client,
    admin_auth_headers,
    tmp_path,
):
    root = tmp_path / "store with trailing space "
    root.mkdir()
    exact_data = b"bytes from the exact registered root"
    (root / "artifact.bin").write_bytes(exact_data)
    repaired_root = Path(str(root).rstrip())
    repaired_root.mkdir()
    (repaired_root / "artifact.bin").write_bytes(b"wrong trimmed-root bytes")
    install_local_registry(client, tmp_path)
    project_id = create_project(client, admin_auth_headers, "Exact local root")

    response = client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name="exact-local-root",
            kind="local_fs",
            root=str(root),
            is_default=False,
        ),
        headers=admin_auth_headers,
    )

    assert response.status_code == 201, response.text
    assert response.json()["data"]["root"] == str(root)
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        uri="store://exact-local-root/artifact.bin",
        source_system="store",
        content_hash=sha256(exact_data),
    )

    resolved = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert resolved.status_code == 200, resolved.text
    body = resolved.json()["data"]
    assert body["status"] == "unresolved"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://[redacted]"
    assert body["content_base64"] is None
    assert body["detail"] == "Store artifact could not be resolved."


def test_create_data_store_requires_contributor(client, scoped_project_member):
    response = client.post(
        "/data-stores",
        json=store_payload(scoped_project_member.visible_project_id),
        headers=scoped_project_member.member_headers,
    )
    # A viewer cannot register a store.
    assert response.status_code == 403
