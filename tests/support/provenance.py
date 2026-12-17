"""Exercise the automatic link detectors with an empty batch proposal."""

from typing import Any

from fastapi.testclient import TestClient

from tests.support.drafts_providers import FakeBatchDraftClient


def run_detection(client: TestClient, headers: dict[str, str], project_id: str) -> dict[str, Any]:
    client.app.state.graph_draft_client_factory = lambda settings: FakeBatchDraftClient()
    run = client.post("/batches/run-now", json={"project_id": project_id}, headers=headers)
    assert run.status_code == 201, run.text
    return run.json()["data"]


def list_links(
    client: TestClient, headers: dict[str, str], project_id: str, status: str = "proposed"
) -> list[dict[str, Any]]:
    response = client.get(
        f"/provenance-links?project_id={project_id}&status={status}", headers=headers
    )
    assert response.status_code == 200
    return response.json()["data"]


def node_by_id(document: dict[str, object], node_id: str) -> dict[str, object]:
    graph = document["@graph"]
    assert isinstance(graph, list)
    for node in graph:
        assert isinstance(node, dict)
        if node.get("@id") == node_id:
            return node
    raise AssertionError(f"Node not found: {node_id}")
