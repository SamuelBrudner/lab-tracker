import json

import pytest

from lab_tracker.artifact_resolution import (
    RcloneCompleted,
    RcloneResolver,
    ResolverRegistry,
)
from lab_tracker.artifact_resolution_limits import (
    MAX_ARTIFACT_BYTE_OFFSET,
    MAX_INLINE_ARTIFACT_BYTES,
)
from tests.artifacts.routes.helpers import rclone_policy
from tests.support.artifacts import create_dataset_with_artifact, sha256


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"max_bytes": True},
        {"max_bytes": False},
        {"max_bytes": 1.0},
        {"max_bytes": "1"},
        {"max_bytes": 0},
        {"max_bytes": -1},
        {"max_bytes": MAX_INLINE_ARTIFACT_BYTES + 1},
        {"byte_start": True, "byte_end": 1},
        {"byte_start": 1.0, "byte_end": 2},
        {"byte_start": "1", "byte_end": 2},
        {"byte_start": -1, "byte_end": 2},
        {
            "byte_start": MAX_ARTIFACT_BYTE_OFFSET + 1,
            "byte_end": MAX_ARTIFACT_BYTE_OFFSET + 1,
        },
        {"byte_start": 0, "byte_end": MAX_ARTIFACT_BYTE_OFFSET + 1},
        {"byte_start": 1},
        {"byte_end": 1},
        {"byte_start": 2, "byte_end": 1},
    ],
)
def test_resolve_endpoint_rejects_invalid_content_bounds(
    client,
    admin_auth_headers,
    invalid_fields,
):
    response = client.post(
        "/external-artifacts/resolve",
        json={
            "entity_type": "dataset",
            "entity_id": "00000000-0000-0000-0000-000000000001",
            **invalid_fields,
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 422, response.text


def test_resolve_endpoint_openapi_publishes_portable_content_bounds(client):
    schema = client.get("/openapi.json").json()["components"]["schemas"][
        "ResolveExternalArtifactRequest"
    ]

    max_bytes_schema = schema["properties"]["max_bytes"]["anyOf"][0]
    byte_start_schema = schema["properties"]["byte_start"]["anyOf"][0]
    byte_end_schema = schema["properties"]["byte_end"]["anyOf"][0]
    assert max_bytes_schema == {
        "type": "integer",
        "maximum": MAX_INLINE_ARTIFACT_BYTES,
        "minimum": 1,
    }
    assert byte_start_schema == {
        "type": "integer",
        "maximum": MAX_ARTIFACT_BYTE_OFFSET,
        "minimum": 0,
    }
    assert byte_end_schema == byte_start_schema


@pytest.mark.parametrize(
    ("source_system", "uri_factory"),
    [
        ("local", lambda artifact: artifact.as_uri()),
        ("http", lambda _artifact: "https://files.example/private.bin"),
        ("rclone", lambda _artifact: "rclone://private/private.bin"),
        (
            "git",
            lambda _artifact: (
                "git+https://git.example/private.git"
                "#private.bin@1111111111111111111111111111111111111111"
            ),
        ),
    ],
)
def test_resolve_endpoint_treats_direct_references_as_metadata_without_dispatch(
    client,
    admin_auth_headers,
    tmp_path,
    source_system,
    uri_factory,
):
    secret = b"operator-owned artifact"
    artifact = tmp_path / "private.bin"
    artifact.write_bytes(secret)
    direct_uri = uri_factory(artifact)
    project_id = client.post(
        "/projects",
        json={"name": f"Direct {source_system} metadata"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]

    class UnexpectedRegistry:
        def resolve_prepared(self, *_args, **_kwargs):
            raise AssertionError("direct reference reached resolver dispatch")

    client.app.state.resolver_registry = UnexpectedRegistry()

    for expected_hash in (sha256(b"bogus"), sha256(secret)):
        dataset_id = create_dataset_with_artifact(
            client,
            admin_auth_headers,
            project_id=project_id,
            source_system=source_system,
            uri=direct_uri,
            content_hash=expected_hash,
        )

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
        assert body["expected_hash"] == expected_hash
        assert body["observed_hash"] is None
        assert body["content_base64"] is None
        assert body["returned_bytes"] == 0
        assert body["detail"] == "Store artifact could not be resolved."
        assert direct_uri not in response.text
        assert secret.decode() not in response.text


def test_resolve_endpoint_denies_direct_reference_from_legacy_manifest_metadata(
    client,
    admin_auth_headers,
):
    project_id = client.post(
        "/projects",
        json={"name": "Legacy direct-reference metadata"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does legacy metadata bypass registered stores?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]["question_id"]
    direct_uri = "https://files.example/private-legacy.bin"
    expected_hash = sha256(b"legacy")
    dataset_response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "metadata": {
                    "external_artifacts": json.dumps(
                        [
                            {
                                "source_system": "http",
                                "uri": direct_uri,
                                "content_hash": expected_hash,
                            }
                        ]
                    )
                }
            },
        },
        headers=admin_auth_headers,
    )
    assert dataset_response.status_code == 201, dataset_response.text
    dataset_id = dataset_response.json()["data"]["dataset_id"]

    class UnexpectedRegistry:
        def resolve_prepared(self, *_args, **_kwargs):
            raise AssertionError("legacy direct reference reached resolver dispatch")

    client.app.state.resolver_registry = UnexpectedRegistry()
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
    assert body["expected_hash"] == expected_hash
    assert body["observed_hash"] is None
    assert body["content_base64"] is None
    assert direct_uri not in response.text


def test_resolve_endpoint_redacts_denied_http_credentials_and_target(
    client,
    admin_auth_headers,
):
    secret = "hunter2"
    project_id = client.post(
        "/projects",
        json={"name": "Denied HTTP target"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="http",
        uri=f"http://user:{secret}@169.254.169.254/latest?token={secret}",
        content_hash=sha256(b"x"),
    )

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
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert secret not in response.text
    assert "169.254.169.254" not in response.text


def test_resolve_endpoint_denies_direct_rclone_before_process_failure(
    client,
    admin_auth_headers,
):
    secret = "private-target-and-stderr"

    def failing_runner(_args):
        raise OSError(secret)

    client.app.state.resolver_registry = ResolverRegistry(
        [
            RcloneResolver(
                runner=failing_runner,
                remote_policy=rclone_policy("private"),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Failed rclone target"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="rclone",
        uri=f"rclone://private/{secret}.bin",
        content_hash=sha256(b"x"),
    )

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
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert body["observed_hash"] is None
    assert secret not in response.text


def test_resolve_endpoint_rejects_decoded_rclone_nul_without_500(
    client,
    admin_auth_headers,
):
    secret = "nul-target-secret"

    def unexpected_runner(_args):
        raise AssertionError("invalid locator must be refused before spawn")

    client.app.state.resolver_registry = ResolverRegistry(
        [
            RcloneResolver(
                runner=unexpected_runner,
                remote_policy=rclone_policy("private"),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Malformed rclone target"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="rclone",
        uri=f"rclone://private/path%00{secret}.bin",
        content_hash=sha256(b"x"),
    )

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
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert secret not in response.text


def test_resolve_endpoint_denies_direct_rclone_before_metadata_subprocess(
    client,
    admin_auth_headers,
):
    secret = "malformed-metadata-target"

    def malformed_runner(_args):
        return RcloneCompleted(returncode=0, stdout=b"[]", stderr=b"private stderr")

    client.app.state.resolver_registry = ResolverRegistry(
        [
            RcloneResolver(
                runner=malformed_runner,
                remote_policy=rclone_policy("private"),
            )
        ]
    )
    project_id = client.post(
        "/projects",
        json={"name": "Malformed rclone metadata"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        source_system="rclone",
        uri=f"rclone://private/{secret}.bin",
        content_hash=sha256(b"x"),
    )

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
    assert body["detail"] == "Store artifact could not be resolved."
    assert body["content_base64"] is None
    assert secret not in response.text
    assert "private stderr" not in response.text
