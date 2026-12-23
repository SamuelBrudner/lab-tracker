"""Store-backed and direct artifact examples shared by both sets of routes."""

import hashlib
from pathlib import Path

from starlette.testclient import TestClient

from lab_tracker.artifact_resolution import (
    LocalFilesystemResolver,
    ResolverRegistry,
)


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def install_local_registry(client: TestClient, allowed_root: Path) -> None:
    client.app.state.resolver_registry = ResolverRegistry(
        [LocalFilesystemResolver(allowed_roots=[allowed_root])]
    )


def create_dataset_with_artifact(
    client: TestClient,
    headers: dict[str, str],
    *,
    project_id: str,
    uri: str,
    content_hash: str,
    source_system: str = "local",
    store_name: str | None = None,
    locator: str | None = None,
) -> str:
    assert (store_name is None) == (locator is None)
    artifact = {"source_system": source_system, "uri": uri, "content_hash": content_hash}
    if store_name is not None and locator is not None:
        artifact.update(store_name=store_name, locator=locator)
    return create_dataset_with_artifacts(client, headers, project_id, [artifact])


def create_dataset_with_artifacts(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    artifacts: list[dict[str, str]],
) -> str:
    question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which artifact resolves?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    )
    assert question.status_code == 201, question.text
    question_id = question.json()["data"]["question_id"]
    response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {"external_artifacts": artifacts},
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["dataset_id"]
