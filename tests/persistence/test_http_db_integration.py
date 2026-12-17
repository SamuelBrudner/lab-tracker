from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lab_tracker.auth import Role
from lab_tracker.db_models import AnalysisModel


def test_project_edit_survives_a_fresh_request(client, admin_auth_headers):
    def request(method, path, **fields):
        response = client.request(
            method, path, headers=admin_auth_headers, json=fields or None
        )
        response.raise_for_status()
        return response.json()["data"]

    original = request("POST", "/projects", name="Pilot", description="One cohort")
    path = f"/projects/{original['project_id']}"
    edited = request("PATCH", path, name="Full study")
    reloaded = request("GET", path)

    assert reloaded["name"] == "Full study"
    assert reloaded["description"] == "One cohort"
    assert reloaded["created_at"] == original["created_at"]
    assert reloaded["updated_at"] == edited["updated_at"]
    before = datetime.fromisoformat(original["updated_at"].replace("Z", "+00:00"))
    after = datetime.fromisoformat(reloaded["updated_at"].replace("Z", "+00:00"))
    assert after > before


def _ids(payload: list[dict[str, object]], key: str) -> set[str]:
    return {str(item[key]) for item in payload}


def _assert_source_file_metadata(
    metadata: dict[str, object],
    *,
    filename: str,
    content_type: str,
    size_bytes: int,
) -> None:
    assert metadata["source_file_name"] == filename
    assert metadata["source_file_content_type"] == content_type
    assert metadata["source_file_size_bytes"] == str(size_bytes)
    assert isinstance(metadata["source_file_checksum"], str)
    assert len(str(metadata["source_file_checksum"])) == 64
    datetime.fromisoformat(str(metadata["source_file_ingested_at"]))


def _admin_headers(client: TestClient) -> dict[str, str]:
    username = f"admin-{uuid4().hex[:8]}"
    password = "secret"
    client.app.state.auth_service.register_user(
        username=username,
        password=password,
        role=Role.ADMIN,
    )
    response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    token = response.json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _admin_headers_with_user_id(client: TestClient) -> tuple[dict[str, str], str]:
    username = f"admin-{uuid4().hex[:8]}"
    password = "secret"
    user = client.app.state.auth_service.register_user(
        username=username,
        password=password,
        role=Role.ADMIN,
    )
    response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    token = response.json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}, str(user.user_id)


def _fail_next_commit(monkeypatch) -> None:
    original_commit = Session.commit
    state = {"failed": False}

    def _commit_once(self, *args, **kwargs):  # noqa: ANN001, ANN202
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("forced commit failure")
        return original_commit(self, *args, **kwargs)

    monkeypatch.setattr(Session, "commit", _commit_once)


def test_list_routes_filter_records_by_creator(client: TestClient):
    owner_headers, owner_id = _admin_headers_with_user_id(client)
    other_headers, other_id = _admin_headers_with_user_id(client)

    project_response = client.post(
        "/projects",
        json={"name": "Creator filter"},
        headers=owner_headers,
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["data"]["project_id"]

    def create_bundle(headers: dict[str, str], label: str) -> dict[str, str]:
        question_response = client.post(
            "/questions",
            json={
                "project_id": project_id,
                "text": f"{label} question",
                "question_type": "descriptive",
            },
            headers=headers,
        )
        assert question_response.status_code == 201
        question_id = question_response.json()["data"]["question_id"]

        dataset_response = client.post(
            "/datasets",
            json={"project_id": project_id, "primary_question_id": question_id},
            headers=headers,
        )
        assert dataset_response.status_code == 201
        dataset_id = dataset_response.json()["data"]["dataset_id"]

        note_response = client.post(
            "/notes",
            json={"project_id": project_id, "raw_content": f"{label} note"},
            headers=headers,
        )
        assert note_response.status_code == 201
        note_id = note_response.json()["data"]["note_id"]

        analysis_response = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": f"{label}-method",
                "code_version": f"{label}-code",
            },
            headers=headers,
        )
        assert analysis_response.status_code == 201
        analysis_id = analysis_response.json()["data"]["analysis_id"]

        claim_response = client.post(
            "/claims",
            json={
                "project_id": project_id,
                "statement": f"{label} claim",
                "confidence": 0.9,
                "supported_by_dataset_ids": [dataset_id],
                "supported_by_analysis_ids": [analysis_id],
            },
            headers=headers,
        )
        assert claim_response.status_code == 201
        claim_id = claim_response.json()["data"]["claim_id"]

        return {
            "question_id": question_id,
            "dataset_id": dataset_id,
            "note_id": note_id,
            "analysis_id": analysis_id,
            "claim_id": claim_id,
        }

    expected = create_bundle(owner_headers, "owner")
    other = create_bundle(other_headers, "other")
    # A collaborator citing the owner's evidence is still the author of their claim.
    linked = client.patch(
        f"/claims/{other['claim_id']}",
        json={
            "supported_by_dataset_ids": [expected["dataset_id"]],
            "supported_by_analysis_ids": [expected["analysis_id"]],
        },
        headers=other_headers,
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["data"]["created_by_user_id"] == other_id
    written = client.get(
        "/claims",
        params={"project_id": project_id, "created_by": other_id},
        headers=owner_headers,
    )
    assert [row["claim_id"] for row in written.json()["data"]] == [other["claim_id"]]

    endpoint_ids = {
        "/questions": "question_id",
        "/datasets": "dataset_id",
        "/notes": "note_id",
        "/analyses": "analysis_id",
        "/claims": "claim_id",
    }
    for endpoint, id_key in endpoint_ids.items():
        response = client.get(
            endpoint,
            params={"project_id": project_id, "created_by": owner_id},
            headers=owner_headers,
        )
        assert response.status_code == 200
        assert [item[id_key] for item in response.json()["data"]] == [expected[id_key]]
        assert response.json()["meta"]["total"] == 1


def test_list_routes_reject_non_uuid_created_by_filter_as_validation_error(app) -> None:
    endpoints = (
        "/questions",
        "/datasets",
        "/notes",
        "/sessions",
        "/analyses",
        "/claims",
        "/visualizations",
        "/exploration-nodes",
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = _admin_headers(client)
        for endpoint in endpoints:
            for bad_value in ("alice", "me", "not-a-uuid"):
                response = client.get(
                    endpoint,
                    params={"created_by": bad_value},
                    headers=headers,
                )
                assert response.status_code == 422, (endpoint, bad_value, response.text)
                assert response.json()["error"]["code"] == "request_validation_error"


def test_core_entity_crud_routes_use_database_persistence(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers

    project_response = client.post(
        "/projects",
        json={"name": "CRUD Integration", "description": "initial"},
        headers=headers,
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["data"]["project_id"]

    project_get_response = client.get(f"/projects/{project_id}", headers=headers)
    assert project_get_response.status_code == 200
    assert project_get_response.json()["data"]["name"] == "CRUD Integration"

    project_list_response = client.get("/projects", headers=headers)
    assert project_list_response.status_code == 200
    assert project_id in _ids(project_list_response.json()["data"], "project_id")

    project_update_response = client.patch(
        f"/projects/{project_id}",
        json={"description": "updated"},
        headers=headers,
    )
    assert project_update_response.status_code == 200
    assert project_update_response.json()["data"]["description"] == "updated"

    question_create_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does the integration path persist?",
            "question_type": "descriptive",
        },
        headers=headers,
    )
    assert question_create_response.status_code == 201
    question_id = question_create_response.json()["data"]["question_id"]

    question_get_response = client.get(f"/questions/{question_id}", headers=headers)
    assert question_get_response.status_code == 200
    assert question_get_response.json()["data"]["project_id"] == project_id

    question_list_response = client.get(
        "/questions",
        params={"project_id": project_id},
        headers=headers,
    )
    assert question_list_response.status_code == 200
    assert question_id in _ids(question_list_response.json()["data"], "question_id")

    question_update_response = client.patch(
        f"/questions/{question_id}",
        json={"status": "active", "text": "Does the database-backed API persist?"},
        headers=headers,
    )
    assert question_update_response.status_code == 200
    assert question_update_response.json()["data"]["status"] == "active"

    dataset_create_response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
        },
        headers=headers,
    )
    assert dataset_create_response.status_code == 201
    dataset_id = dataset_create_response.json()["data"]["dataset_id"]

    dataset_get_response = client.get(f"/datasets/{dataset_id}", headers=headers)
    assert dataset_get_response.status_code == 200
    assert dataset_get_response.json()["data"]["project_id"] == project_id

    dataset_list_response = client.get(
        "/datasets",
        params={"project_id": project_id},
        headers=headers,
    )
    assert dataset_list_response.status_code == 200
    assert dataset_id in _ids(dataset_list_response.json()["data"], "dataset_id")

    file_upload_response = client.post(
        f"/datasets/{dataset_id}/files",
        files={"file": ("data.bin", b"integration-test-data", "application/octet-stream")},
        headers=headers,
    )
    assert file_upload_response.status_code == 201

    dataset_update_response = client.patch(
        f"/datasets/{dataset_id}",
        json={"status": "committed"},
        headers=headers,
    )
    assert dataset_update_response.status_code == 200
    assert dataset_update_response.json()["data"]["status"] == "committed"

    note_create_response = client.post(
        "/notes",
        json={"project_id": project_id, "raw_content": "capture log"},
        headers=headers,
    )
    assert note_create_response.status_code == 201
    note_id = note_create_response.json()["data"]["note_id"]

    note_get_response = client.get(f"/notes/{note_id}", headers=headers)
    assert note_get_response.status_code == 200
    assert note_get_response.json()["data"]["project_id"] == project_id

    note_list_response = client.get(
        "/notes",
        params={"project_id": project_id},
        headers=headers,
    )
    assert note_list_response.status_code == 200
    assert note_id in _ids(note_list_response.json()["data"], "note_id")

    note_update_response = client.patch(
        f"/notes/{note_id}",
        json={
            "transcribed_text": "transcribed capture",
            "metadata": {
                "source": "integration",
                "run": 7,
                "verified": True,
                "score": 1.5,
            },
        },
        headers=headers,
    )
    assert note_update_response.status_code == 200
    note_payload = note_update_response.json()["data"]
    assert note_payload["transcribed_text"] == "transcribed capture"
    assert note_payload["metadata"] == {
        "source": "integration",
        "run": "7",
        "verified": "True",
        "score": "1.5",
    }

    note_delete_response = client.delete(f"/notes/{note_id}", headers=headers)
    assert note_delete_response.status_code == 200
    assert client.get(f"/notes/{note_id}", headers=headers).status_code == 404

    dataset_delete_response = client.delete(f"/datasets/{dataset_id}", headers=headers)
    assert dataset_delete_response.status_code == 422
    assert client.get(f"/datasets/{dataset_id}", headers=headers).status_code == 200

    question_delete_response = client.delete(f"/questions/{question_id}", headers=headers)
    assert question_delete_response.status_code == 422
    assert client.get(f"/questions/{question_id}", headers=headers).status_code == 200

    disposable_question_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can staged records still be deleted?",
            "question_type": "descriptive",
        },
        headers=headers,
    )
    assert disposable_question_response.status_code == 201
    disposable_question_id = disposable_question_response.json()["data"]["question_id"]
    disposable_dataset_response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": disposable_question_id,
        },
        headers=headers,
    )
    assert disposable_dataset_response.status_code == 201
    disposable_dataset_id = disposable_dataset_response.json()["data"]["dataset_id"]

    staged_dataset_delete_response = client.delete(
        f"/datasets/{disposable_dataset_id}",
        headers=headers,
    )
    assert staged_dataset_delete_response.status_code == 200
    assert client.get(f"/datasets/{disposable_dataset_id}", headers=headers).status_code == 404

    question_delete_response = client.delete(
        f"/questions/{disposable_question_id}",
        headers=headers,
    )
    assert question_delete_response.status_code == 200
    assert client.get(f"/questions/{disposable_question_id}", headers=headers).status_code == 404

    project_delete_response = client.delete(f"/projects/{project_id}", headers=headers)
    assert project_delete_response.status_code == 200
    assert client.get(f"/projects/{project_id}", headers=headers).status_code == 404


def test_analysis_commit_route_is_atomic_on_failure(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers

    project_id = client.post(
        "/projects",
        json={"name": "Atomic analysis"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does atomic commit hold?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
        },
        headers=headers,
    ).json()["data"]["dataset_id"]
    upload_response = client.post(
        f"/datasets/{dataset_id}/files",
        files={"file": ("data.bin", b"atomic-test", "application/octet-stream")},
        headers=headers,
    )
    assert upload_response.status_code == 201
    commit_dataset = client.patch(
        f"/datasets/{dataset_id}",
        json={"status": "committed"},
        headers=headers,
    )
    assert commit_dataset.status_code == 200

    analysis_response = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-1",
            "code_version": "v1",
        },
        headers=headers,
    )
    assert analysis_response.status_code == 201
    analysis_id = analysis_response.json()["data"]["analysis_id"]

    commit_response = client.post(
        f"/analyses/{analysis_id}/commit",
        json={
            "environment_hash": "env-1",
            "claims": [
                {
                    "statement": "Signal is stable",
                    "confidence": 0.8,
                    "status": "supported",
                }
            ],
            "visualizations": [
                {
                    "viz_type": "line",
                    "file_path": "figs/signal.png",
                    "related_claim_ids": ["11111111-1111-1111-1111-111111111111"],
                }
            ],
        },
        headers=headers,
    )
    assert commit_response.status_code == 404

    analysis_get = client.get(f"/analyses/{analysis_id}", headers=headers)
    claims_get = client.get("/claims", params={"project_id": project_id}, headers=headers)
    visualizations_get = client.get(
        "/visualizations",
        params={"analysis_id": analysis_id},
        headers=headers,
    )

    assert analysis_get.status_code == 200
    assert analysis_get.json()["data"]["status"] == "staged"
    assert claims_get.status_code == 200
    assert claims_get.json()["data"] == []
    assert visualizations_get.status_code == 200
    assert visualizations_get.json()["data"] == []


def test_list_analyses_supports_recent_first_bounded_order(client: TestClient):
    headers = _admin_headers(client)
    project_id = client.post(
        "/projects",
        json={"name": "Recent analyses"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which analyses are recent?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "kind": "entity",
                        "source_system": "s3",
                        "uri": "s3://lab-tracker/recent-analyses/manifest.json",
                        "content_hash": "sha256:recent-analyses",
                    }
                ]
            },
        },
        headers=headers,
    )
    assert dataset.status_code == 201
    dataset_id = dataset.json()["data"]["dataset_id"]

    analysis_ids: list[str] = []
    for index in range(6):
        analysis = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": f"method-{index}",
                "code_version": "v1",
                "status": "committed",
            },
            headers=headers,
        )
        assert analysis.status_code == 201
        analysis_ids.append(analysis.json()["data"]["analysis_id"])

    base_created_at = datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc)
    with client.app.state.db_session_factory() as session:
        for index, analysis_id in enumerate(analysis_ids):
            row = session.get(AnalysisModel, analysis_id)
            assert row is not None
            row.created_at = base_created_at + timedelta(minutes=index)
            row.updated_at = row.created_at
        session.commit()

    response = client.get(
        "/analyses",
        params={
            "project_id": project_id,
            "status": "committed",
            "limit": 3,
            "recent_first": "true",
        },
        headers=headers,
    )

    assert response.status_code == 200
    payload = response.json()
    assert [item["analysis_id"] for item in payload["data"]] == list(reversed(analysis_ids[-3:]))
    assert payload["meta"]["limit"] == 3
    assert payload["meta"]["total"] == 6


def test_list_analyses_supports_time_window_for_progress_reports(client: TestClient):
    """A 'since last July' window returns only in-range committed analyses.

    This is the retrieval backbone of the progress-report use case: pull the
    advances committed within a window so an assistant can synthesize them.
    """

    headers = _admin_headers(client)
    project_id = client.post(
        "/projects",
        json={"name": "Windowed analyses"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which analyses fall in the window?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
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
                        "kind": "entity",
                        "source_system": "s3",
                        "uri": "s3://lab-tracker/windowed/manifest.json",
                        "content_hash": "sha256:windowed",
                    }
                ]
            },
        },
        headers=headers,
    ).json()["data"]["dataset_id"]

    def create(status: str) -> dict:
        response = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": f"method-{uuid4()}",
                "code_version": "v1",
                "status": status,
            },
            headers=headers,
        )
        assert response.status_code == 201
        return response.json()["data"]

    def window(**bounds: str) -> list[str]:
        response = client.get(
            "/analyses",
            params={
                "project_id": project_id,
                "status": "committed",
                "recent_first": True,
                **bounds,
            },
            headers=headers,
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["meta"]["total"] == len(payload["data"])
        return [item["analysis_id"] for item in payload["data"]]

    earlier = create("committed")
    staged = create("staged")
    assert staged["committed_at"] is None
    path = "/analyses/" + staged["analysis_id"]
    result = client.post(f"{path}/commit", json={}, headers=headers)
    assert result.status_code == 200
    cutoff = result.json()["data"]["analysis"]["committed_at"]
    later = create("staged")
    updated = client.patch(
        "/analyses/" + later["analysis_id"], json={"status": "committed"}, headers=headers
    )
    assert updated.status_code == 200
    end = updated.json()["data"]["committed_at"]

    # A repeated commit must not move the original into another reporting period.
    retry = client.post(f"{path}/commit", json={}, headers=headers)
    assert retry.status_code == 200
    assert window(since=cutoff) == [later["analysis_id"], staged["analysis_id"]]
    assert window(until=cutoff) == [earlier["analysis_id"]]
    assert window(since=cutoff, until=end) == [staged["analysis_id"]]


def test_evidence_authoring_routes_create_and_filter_graph_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers

    project_id = client.post(
        "/projects",
        json={"name": "Evidence authoring"},
        headers=headers,
    ).json()["data"]["project_id"]
    primary_question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which result should be preserved?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    secondary_question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which control supports the result?",
            "question_type": "method_dev",
        },
        headers=headers,
    ).json()["data"]["question_id"]

    dataset_response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": primary_question_id,
            "secondary_question_ids": [secondary_question_id],
            "status": "staged",
        },
        headers=headers,
    )
    assert dataset_response.status_code == 201
    dataset_payload = dataset_response.json()["data"]
    dataset_id = dataset_payload["dataset_id"]
    assert dataset_payload["status"] == "staged"
    assert {(link["question_id"], link["role"]) for link in dataset_payload["question_links"]} == {
        (primary_question_id, "primary"),
        (secondary_question_id, "secondary"),
    }

    analysis_response = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "publication:eLife-2021-vae-feature-space",
            "code_version": "published-pdf:elife-67855-v2",
        },
        headers=headers,
    )
    assert analysis_response.status_code == 201
    analysis_id = analysis_response.json()["data"]["analysis_id"]

    proposed_claim_response = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Juvenile song syllables occupy a structured feature space.",
            "confidence": 65.0,
            "status": "proposed",
        },
        headers=headers,
    )
    assert proposed_claim_response.status_code == 201
    proposed_claim_id = proposed_claim_response.json()["data"]["claim_id"]

    supported_claim_response = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "The analysis supports the retained figure interpretation.",
            "confidence": 86.0,
            "status": "supported",
            "supported_by_analysis_ids": [analysis_id],
        },
        headers=headers,
    )
    assert supported_claim_response.status_code == 201
    supported_claim_id = supported_claim_response.json()["data"]["claim_id"]

    visualization_response = client.post(
        "/visualizations",
        json={
            "analysis_id": analysis_id,
            "viz_type": "paper_figure",
            "file_path": "doi:10.1371/journal.pcbi.1011051#fig5",
            "caption": "Published figure locator for retrospective evidence.",
            "related_claim_ids": [supported_claim_id],
        },
        headers=headers,
    )
    assert visualization_response.status_code == 201
    visualization_id = visualization_response.json()["data"]["viz_id"]

    claim_note_response = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Source note for supported claim.",
            "targets": [{"entity_type": "claim", "entity_id": supported_claim_id}],
        },
        headers=headers,
    )
    assert claim_note_response.status_code == 201
    visualization_note_response = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Source note for visualization.",
            "targets": [{"entity_type": "visualization", "entity_id": visualization_id}],
        },
        headers=headers,
    )
    assert visualization_note_response.status_code == 201

    datasets = client.get(
        "/datasets",
        params={"project_id": project_id, "status": "staged"},
        headers=headers,
    )
    analyses = client.get(
        "/analyses",
        params={"project_id": project_id, "dataset_id": dataset_id},
        headers=headers,
    )
    claims = client.get("/claims", params={"project_id": project_id}, headers=headers)
    visualizations = client.get(
        "/visualizations",
        params={"project_id": project_id, "claim_id": supported_claim_id},
        headers=headers,
    )
    claim_notes = client.get(
        "/notes",
        params={
            "project_id": project_id,
            "target_entity_type": "claim",
            "target_entity_id": supported_claim_id,
        },
        headers=headers,
    )
    visualization_notes = client.get(
        "/notes",
        params={
            "project_id": project_id,
            "target_entity_type": "visualization",
            "target_entity_id": visualization_id,
        },
        headers=headers,
    )
    claim_type_notes = client.get(
        "/notes",
        params={"project_id": project_id, "target_entity_type": "claim"},
        headers=headers,
    )
    visualization_id_notes = client.get(
        "/notes",
        params={"project_id": project_id, "target_entity_id": visualization_id},
        headers=headers,
    )

    assert dataset_id in _ids(datasets.json()["data"], "dataset_id")
    assert analysis_id in _ids(analyses.json()["data"], "analysis_id")
    assert {proposed_claim_id, supported_claim_id}.issubset(_ids(claims.json()["data"], "claim_id"))
    assert visualization_id in _ids(visualizations.json()["data"], "viz_id")
    assert claim_notes.json()["data"][0]["targets"] == [
        {"entity_type": "claim", "entity_id": supported_claim_id}
    ]
    assert visualization_notes.json()["data"][0]["targets"] == [
        {"entity_type": "visualization", "entity_id": visualization_id}
    ]
    assert claim_type_notes.json()["data"][0]["targets"] == [
        {"entity_type": "claim", "entity_id": supported_claim_id}
    ]
    assert visualization_id_notes.json()["data"][0]["targets"] == [
        {"entity_type": "visualization", "entity_id": visualization_id}
    ]


def test_evidence_authoring_routes_reject_invalid_graph_writes(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers

    project_id = client.post(
        "/projects",
        json={"name": "Evidence validation"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which invalid writes are rejected?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={"project_id": project_id, "primary_question_id": question_id},
        headers=headers,
    ).json()["data"]["dataset_id"]
    analysis_id = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-1",
            "code_version": "v1",
        },
        headers=headers,
    ).json()["data"]["analysis_id"]

    supported_without_evidence = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Unsupported supported claim",
            "confidence": 80.0,
            "status": "supported",
        },
        headers=headers,
    )
    assert supported_without_evidence.status_code == 422
    assert "Supported claims require" in supported_without_evidence.json()["error"]["message"]

    proposed_claim = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Proposed before support review",
            "confidence": 50.0,
        },
        headers=headers,
    )
    assert proposed_claim.status_code == 201
    proposed_claim_id = proposed_claim.json()["data"]["claim_id"]
    unsupported_transition = client.patch(
        f"/claims/{proposed_claim_id}",
        json={
            "statement": "Must not persist",
            "confidence": 90.0,
            "status": "supported",
        },
        headers=headers,
    )
    assert unsupported_transition.status_code == 422
    reloaded_claim = client.get(
        f"/claims/{proposed_claim_id}",
        headers=headers,
    )
    assert reloaded_claim.status_code == 200
    assert reloaded_claim.json()["data"]["statement"] == "Proposed before support review"
    assert reloaded_claim.json()["data"]["confidence"] == 50.0
    assert reloaded_claim.json()["data"]["status"] == "proposed"

    visualization_with_unknown_claim = client.post(
        "/visualizations",
        json={
            "analysis_id": analysis_id,
            "viz_type": "line",
            "file_path": "figs/line.png",
            "related_claim_ids": ["11111111-1111-1111-1111-111111111111"],
        },
        headers=headers,
    )
    assert visualization_with_unknown_claim.status_code == 404

    committed_dataset_without_files = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
        },
        headers=headers,
    )
    assert committed_dataset_without_files.status_code == 422
    assert "At least one file" in committed_dataset_without_files.json()["error"]["message"]


def test_question_list_paginates_beyond_200_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Pagination Project"},
        headers=headers,
    ).json()["data"]["project_id"]

    for index in range(205):
        response = client.post(
            "/questions",
            json={
                "project_id": project_id,
                "text": f"Paginated question {index}",
                "question_type": "descriptive",
            },
            headers=headers,
        )
        assert response.status_code == 201

    page = client.get(
        "/questions",
        params={"project_id": project_id, "limit": 200, "offset": 200},
        headers=headers,
    )
    assert page.status_code == 200
    payload = page.json()
    assert payload["meta"] == {"limit": 200, "offset": 200, "total": 205}
    assert len(payload["data"]) == 5


def test_question_routes_store_and_filter_hierarchy(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Question hierarchy"},
        headers=headers,
    ).json()["data"]["project_id"]
    other_project_id = client.post(
        "/projects",
        json={"name": "Other hierarchy project"},
        headers=headers,
    ).json()["data"]["project_id"]

    root_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "What motivates this experiment?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    child_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which atomic behavior changes?",
            "question_type": "hypothesis_driven",
            "parent_question_ids": [root_id],
        },
        headers=headers,
    )
    assert child_response.status_code == 201
    child_payload = child_response.json()["data"]
    child_id = child_payload["question_id"]
    assert child_payload["parent_question_ids"] == [root_id]

    grandchild_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which control explains the change?",
            "question_type": "method_dev",
            "parent_question_ids": [child_id],
        },
        headers=headers,
    ).json()["data"]["question_id"]

    direct_children = client.get(
        "/questions",
        params={"project_id": project_id, "parent_question_id": root_id},
        headers=headers,
    )
    assert direct_children.status_code == 200
    assert _ids(direct_children.json()["data"], "question_id") == {child_id}

    descendants = client.get(
        "/questions",
        params={"project_id": project_id, "ancestor_question_id": root_id},
        headers=headers,
    )
    assert descendants.status_code == 200
    assert _ids(descendants.json()["data"], "question_id") == {child_id, grandchild_id}

    other_question_id = client.post(
        "/questions",
        json={
            "project_id": other_project_id,
            "text": "A question from another project",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    cross_project_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Should cross-project parents fail?",
            "question_type": "other",
            "parent_question_ids": [other_question_id],
        },
        headers=headers,
    )
    assert cross_project_response.status_code == 422

    cycle_response = client.patch(
        f"/questions/{root_id}",
        json={"parent_question_ids": [grandchild_id]},
        headers=headers,
    )
    assert cycle_response.status_code == 422


def test_question_refactor_routes_persist_supersession_and_relationship_moves(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Question refactor routes"},
        headers=headers,
    ).json()["data"]["project_id"]
    source_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does this broad question need refactoring?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    child_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which child should follow the refined question?",
            "question_type": "method_dev",
            "parent_question_ids": [source_id],
        },
        headers=headers,
    ).json()["data"]["question_id"]
    note_id = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Move this interpretation to the refined question.",
            "targets": [{"entity_type": "question", "entity_id": source_id}],
        },
        headers=headers,
    ).json()["data"]["note_id"]

    missing_reason = client.post(
        f"/questions/{source_id}/refactor",
        json={
            "replacement": {
                "text": "Missing reason replacement",
                "question_type": "descriptive",
                "status": "staged",
            },
        },
        headers=headers,
    )
    assert missing_reason.status_code == 422

    response = client.post(
        f"/questions/{source_id}/refactor",
        json={
            "replacement": {
                "text": "Which concrete comparison should this project test?",
                "question_type": "hypothesis_driven",
                "status": "active",
            },
            "reason": "Make the project question testable before work begins.",
            "child_question_ids_to_reparent": [child_id],
            "note_ids_to_retarget": [note_id],
        },
        headers=headers,
    )

    assert response.status_code == 201
    payload = response.json()["data"]
    replacement_id = payload["replacement_question"]["question_id"]
    assert payload["source_question"]["status"] == "superseded"
    assert payload["source_question"]["superseded_by_question_id"] == replacement_id
    assert payload["replacement_question"]["supersedes_question_id"] == source_id
    assert payload["refactor"]["source_question_id"] == source_id
    assert payload["refactor"]["replacement_question_id"] == replacement_id
    assert payload["refactor"]["relationship_changes"] == {
        "child_question_ids_reparented": [child_id],
        "note_ids_retargeted": [note_id],
        "dataset_session_analysis_claim_links_moved": False,
    }

    child = client.get(f"/questions/{child_id}", headers=headers)
    assert child.status_code == 200
    assert child.json()["data"]["parent_question_ids"] == [replacement_id]
    note = client.get(f"/notes/{note_id}", headers=headers)
    assert note.status_code == 200
    assert note.json()["data"]["targets"] == [
        {"entity_type": "question", "entity_id": replacement_id}
    ]
    source_history = client.get(f"/questions/{source_id}/refactors", headers=headers)
    replacement_history = client.get(f"/questions/{replacement_id}/refactors", headers=headers)
    assert source_history.status_code == 200
    assert replacement_history.status_code == 200
    assert source_history.json()["data"][0]["refactor_id"] == payload["refactor"]["refactor_id"]
    assert (
        replacement_history.json()["data"][0]["refactor_id"] == payload["refactor"]["refactor_id"]
    )


def test_question_refactor_history_pages_include_both_replacements(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Question refactor paging"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which question starts the refactor chain?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    middle_id = None
    expected = []
    for step in range(2):
        refactor = client.post(
            f"/questions/{question_id}/refactor",
            json={
                "replacement": {
                    "text": f"Refined question step {step}",
                    "question_type": "descriptive",
                    "status": "active",
                },
                "reason": f"Refactor step {step}.",
            },
            headers=headers,
        )
        assert refactor.status_code == 201, refactor.text
        expected.append(refactor.json()["data"]["refactor"]["refactor_id"])
        question_id = refactor.json()["data"]["replacement_question"]["question_id"]
        if middle_id is None:
            middle_id = question_id

    for offset in range(3):
        page = client.get(
            f"/questions/{middle_id}/refactors",
            params={"limit": 1, "offset": offset},
            headers=headers,
        )
        assert page.status_code == 200
        assert page.json()["meta"]["total"] == 2
        assert [row["refactor_id"] for row in page.json()["data"]] == expected[offset : offset + 1]


def test_recent_notes_filter_by_capture_source_before_paging(client, admin_auth_headers):
    project = client.post("/projects", json={"name": "Recents"}, headers=admin_auth_headers).json()[
        "data"
    ]["project_id"]
    for text, source in [
        ("first", "mobile_capture"),
        ("second", "mobile_capture"),
        ("third", "mobile_capture"),
        ("latest", "share_target"),
    ]:
        saved = client.post(
            "/notes",
            json={
                "project_id": project,
                "raw_content": text,
                "metadata": {"capture_source": source},
            },
            headers=admin_auth_headers,
        )
        assert saved.status_code == 201

    def page(**params):
        result = client.get(
            "/notes",
            params={"project_id": project, "limit": 2, **params},
            headers=admin_auth_headers,
        ).json()
        return [item["raw_content"] for item in result["data"]], result["meta"]["total"]

    assert page() == (["first", "second"], 4)
    assert page(recent_first=True) == (["latest", "third"], 4)
    assert page(recent_first=True, capture_source="mobile_capture") == (["third", "second"], 3)
    assert page(recent_first=True, capture_source="mobile_capture", offset=2) == (["first"], 3)


def test_note_routes_support_target_filters_and_multipart_upload(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Notes Project"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which dataset note is linked?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
        },
        headers=headers,
    ).json()["data"]["dataset_id"]

    multipart_upload = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "transcribed_text": "typed capture",
            "targets": json.dumps(
                [
                    {
                        "entity_id": dataset_id,
                        "entity_type": "dataset",
                    }
                ]
            ),
            "metadata": json.dumps(
                {
                    "source": "camera",
                    "source_file_created_at": "2026-04-20T01:02:03Z",
                    "source_file_last_modified_ms": 1769904000000,
                }
            ),
        },
        files={"file": ("capture.txt", b"raw-capture", "text/plain")},
        headers=headers,
    )
    assert multipart_upload.status_code == 201
    multipart_payload = multipart_upload.json()["data"]
    assert multipart_payload["transcribed_text"] == "typed capture"
    assert multipart_payload["metadata"]["source"] == "camera"
    assert multipart_payload["metadata"]["source_file_created_at"] == "2026-04-20T01:02:03+00:00"
    assert multipart_payload["metadata"]["source_file_last_modified_ms"] == "1769904000000"
    assert (
        multipart_payload["metadata"]["source_file_last_modified_at"] == "2026-02-01T00:00:00+00:00"
    )
    _assert_source_file_metadata(
        multipart_payload["metadata"],
        filename="capture.txt",
        content_type="text/plain",
        size_bytes=len(b"raw-capture"),
    )
    assert multipart_payload["raw_asset"]["filename"] == "capture.txt"
    assert multipart_payload["targets"][0]["entity_type"] == "dataset"
    assert multipart_payload["targets"][0]["entity_id"] == dataset_id

    raw_download = client.get(
        f"/notes/{multipart_payload['note_id']}/raw",
        headers=headers,
    )
    assert raw_download.status_code == 200
    assert raw_download.content == b"raw-capture"

    filtered = client.get(
        "/notes",
        params={
            "project_id": project_id,
            "target_entity_type": "dataset",
            "target_entity_id": dataset_id,
        },
        headers=headers,
    )
    assert filtered.status_code == 200
    filtered_payload = filtered.json()
    assert filtered_payload["meta"]["total"] == 1
    assert _ids(filtered_payload["data"], "note_id") == {multipart_payload["note_id"]}


def test_removed_note_upload_route_returns_404(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    response = client.post("/notes/upload", json={}, headers=admin_auth_headers)
    assert response.status_code == 404


def test_note_multipart_upload_cleans_up_raw_asset_on_failure(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    storage_root = Path(client.app.state.raw_note_storage._base_path)
    before = sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []

    response = client.post(
        "/notes/upload-file",
        data={"project_id": str(uuid4())},
        files={"file": ("capture.txt", b"raw-capture", "text/plain")},
        headers=admin_auth_headers,
    )

    assert response.status_code == 404
    after = sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []
    assert after == before


def test_note_multipart_upload_rejects_invalid_targets_without_leaking_raw_asset(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Invalid targets cleanup"},
        headers=headers,
    ).json()["data"]["project_id"]
    storage_root = Path(client.app.state.raw_note_storage._base_path)
    before = sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []

    response = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "targets": "{not json",
        },
        files={"file": ("capture.txt", b"raw-capture", "text/plain")},
        headers=headers,
    )

    assert response.status_code == 422
    after = sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []
    assert after == before


def test_note_multipart_upload_rejects_invalid_metadata_without_leaking_raw_asset(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Invalid metadata cleanup"},
        headers=headers,
    ).json()["data"]["project_id"]
    storage_root = Path(client.app.state.raw_note_storage._base_path)
    before = sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []

    response = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": '{"source": {"kind": "camera"}}',
        },
        files={"file": ("capture.txt", b"raw-capture", "text/plain")},
        headers=headers,
    )

    assert response.status_code == 422
    after = sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []
    assert after == before


def test_note_multipart_upload_cleans_up_raw_asset_when_request_commit_fails(app, monkeypatch):
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = _admin_headers(client)
        project_id = client.post(
            "/projects",
            json={"name": "Multipart note upload rollback"},
            headers=headers,
        ).json()["data"]["project_id"]
        storage_root = Path(client.app.state.raw_note_storage._base_path)

        _fail_next_commit(monkeypatch)
        response = client.post(
            "/notes/upload-file",
            data={"project_id": project_id},
            files={"file": ("rollback.txt", b"rollback-note", "text/plain")},
            headers=headers,
        )

        assert response.status_code == 500
        remaining = (
            sorted(path.name for path in storage_root.iterdir()) if storage_root.exists() else []
        )
        assert remaining == []

        listed = client.get("/notes", params={"project_id": project_id}, headers=headers)
        assert listed.status_code == 200
        assert listed.json()["meta"]["total"] == 0


def test_note_delete_preserves_raw_asset_when_request_commit_fails(app, monkeypatch):
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = _admin_headers(client)
        project_id = client.post(
            "/projects",
            json={"name": "Note delete rollback"},
            headers=headers,
        ).json()["data"]["project_id"]
        upload = client.post(
            "/notes/upload-file",
            data={"project_id": project_id},
            files={"file": ("rollback.txt", b"rollback-note", "text/plain")},
            headers=headers,
        )
        assert upload.status_code == 201
        note_id = upload.json()["data"]["note_id"]
        storage_root = Path(client.app.state.raw_note_storage._base_path)
        before = sorted(path.name for path in storage_root.iterdir())
        assert len(before) == 1

        _fail_next_commit(monkeypatch)
        response = client.delete(f"/notes/{note_id}", headers=headers)

        assert response.status_code == 500
        after = sorted(path.name for path in storage_root.iterdir())
        assert after == before

        loaded = client.get(f"/notes/{note_id}", headers=headers)
        assert loaded.status_code == 200


def test_write_routes_reject_unknown_and_removed_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Audit project"},
        headers=headers,
    ).json()["data"]["project_id"]

    project_response = client.post(
        "/projects",
        json={"name": "Audit project", "created_by": "spoofed-user"},
        headers=headers,
    )
    assert project_response.status_code == 422

    question_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Should actor identity be derived server side?",
            "question_type": "descriptive",
            "created_by": "spoofed-user",
            "source_provenance": "ocr://note-123",
        },
        headers=headers,
    )
    assert question_response.status_code == 422

    note_response = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "audit test note",
            "created_by": "spoofed-user",
            "extracted_entities": [{"label": "Neuron"}],
        },
        headers=headers,
    )
    assert note_response.status_code == 422

    session_response = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
            "created_by": "spoofed-user",
            "status": "closed",
        },
        headers=headers,
    )
    assert session_response.status_code == 422


def test_analysis_create_rejects_unknown_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Analysis audit"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can analysis authorship be spoofed?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={"project_id": project_id, "primary_question_id": question_id},
        headers=headers,
    ).json()["data"]["dataset_id"]

    analysis_response = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-1",
            "code_version": "v1",
            "executed_by": "spoofed-user",
        },
        headers=headers,
    )
    assert analysis_response.status_code == 422


def test_project_delete_cleans_up_only_its_own_attachments(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    def create(path, **kwargs):
        response = client.post(path, headers=admin_auth_headers, **kwargs)
        assert response.status_code == 201, response.text
        return response.json()["data"]

    def save_project(name):
        project = create("/projects", json={"name": name})["project_id"]
        question = create(
            "/questions",
            json={"project_id": project, "text": "Keep these?", "question_type": "descriptive"},
        )
        dataset = create(
            "/datasets",
            json={"project_id": project, "primary_question_id": question["question_id"]},
        )["dataset_id"]
        files = f"/datasets/{dataset}/files"
        data = f"{name} data".encode()
        upload = create(files, files={"file": ("data.bin", data, "application/octet-stream")})
        content = f"{name} note".encode()
        note = create(
            "/notes/upload-file",
            data={"project_id": project},
            files={"file": ("capture.txt", content, "text/plain")},
        )
        return project, {
            f"{files}/{upload['file_id']}/download": data,
            f"/notes/{note['note_id']}/raw": content,
        }

    def check_downloads(expected):
        for path, content in expected.items():
            response = client.get(path, headers=admin_auth_headers)
            assert response.status_code == 200, response.text
            assert response.content == content

    def stored_files():
        roots = (
            Path(client.app.state.file_storage_backend.base_path),
            Path(client.app.state.settings.note_storage_path),
        )
        return {path for root in roots for path in root.rglob("*") if path.is_file()}

    _, kept = save_project("Kept")
    originals = stored_files()
    project, discarded = save_project("Discarded")
    check_downloads(kept)
    check_downloads(discarded)
    assert originals < stored_files()

    deleted = client.delete(f"/projects/{project}", headers=admin_auth_headers)
    assert deleted.status_code == 200, deleted.text
    assert client.get(f"/projects/{project}", headers=admin_auth_headers).status_code == 404
    for path in discarded:
        assert client.get(path, headers=admin_auth_headers).status_code == 404
    check_downloads(kept)
    assert stored_files() == originals


def test_note_raw_download_sanitizes_attachment_filename(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Filename sanitization"},
        headers=headers,
    ).json()["data"]["project_id"]

    upload_response = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ('../../bad"\r\nname.txt', b"raw-capture", "text/plain")},
        headers=headers,
    )
    assert upload_response.status_code == 201
    note_id = upload_response.json()["data"]["note_id"]

    raw_download = client.get(f"/notes/{note_id}/raw", headers=headers)
    assert raw_download.status_code == 200
    assert raw_download.content == b"raw-capture"
    assert raw_download.headers["content-disposition"] == ('attachment; filename="bad\'__name.txt"')


def test_note_raw_text_endpoint_is_bounded_and_marks_text_assets(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project_id = client.post(
        "/projects",
        json={"name": "Commit evidence preview"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    content = "αβγ\n## Diff\ndiff --git a/a.py b/a.py\n".encode()
    upload = client.post(
        "/notes/quick-capture",
        data={"project_id": project_id},
        files={"file": ("commit.md", content, "text/markdown")},
        headers=admin_auth_headers,
    )
    assert upload.status_code == 201, upload.text
    note = upload.json()["data"]
    assert note["raw_asset"]["is_text"] is True

    preview = client.get(
        f"/notes/{note['note_id']}/raw-text",
        params={"max_chars": 3},
        headers=admin_auth_headers,
    )

    assert preview.status_code == 200, preview.text
    payload = preview.json()["data"]
    assert payload["text"] == "αβγ"
    assert payload["included_bytes"] == len("αβγ".encode())
    assert payload["omitted_bytes"] == len(content) - len("αβγ".encode())
    assert payload["truncated"] is True


def test_quick_capture_stages_note_with_minimal_payload(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Quick capture"},
        headers=headers,
    ).json()["data"]["project_id"]

    for filename, content, content_type in (
        ("snap.jpg", b"jpeg-bytes", "image/jpeg"),
        ("memo.m4a", b"audio-bytes", "audio/mp4"),
        ("note.txt", b"plain text capture", "text/plain"),
    ):
        response = client.post(
            "/notes/quick-capture",
            data={"project_id": project_id},
            files={"file": (filename, content, content_type)},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        payload = response.json()["data"]
        assert payload["status"] == "staged"
        assert payload["project_id"] == project_id
        assert payload["raw_asset"]["filename"] == filename
        assert payload["raw_asset"]["content_type"] == content_type
        assert payload["transcribed_text"] is None
        assert payload["targets"] == []
        _assert_source_file_metadata(
            payload["metadata"],
            filename=filename,
            content_type=content_type,
            size_bytes=len(content),
        )

        raw_download = client.get(
            f"/notes/{payload['note_id']}/raw",
            headers=headers,
        )
        assert raw_download.status_code == 200
        assert raw_download.content == content


@pytest.mark.parametrize("endpoint", ["/notes/quick-capture", "/notes/upload-file"])
def test_capture_upload_reuses_client_capture_id_on_retry(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    endpoint: str,
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Capture idempotency"},
        headers=headers,
    ).json()["data"]["project_id"]
    capture_id = "capture-once"
    original = b"first-capture"

    def upload(content):
        return client.post(
            endpoint,
            data={"project_id": project_id, "client_capture_id": capture_id},
            files={"file": ("first.txt", content, "text/plain")},
            headers=headers,
        )

    first = upload(original)
    assert first.status_code == 201, first.text
    note_id = first.json()["data"]["note_id"]
    retry = upload(original)
    assert retry.status_code == 200, retry.text
    saved = retry.json()["data"]
    assert saved["note_id"] == note_id
    assert saved["raw_asset"]["filename"] == "first.txt"
    assert saved["client_capture_id"] == capture_id
    assert client.get(f"/notes/{note_id}/raw", headers=headers).content == original

    conflict = upload(b"retry-capture")
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "conflict"
    assert client.get(f"/notes/{note_id}/raw", headers=headers).content == original
    listed = client.get("/notes", params={"project_id": project_id}, headers=headers)
    assert [item["note_id"] for item in listed.json()["data"]] == [note_id]


def test_quick_capture_rejects_missing_required_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Quick capture validation"},
        headers=headers,
    ).json()["data"]["project_id"]

    missing_file = client.post(
        "/notes/quick-capture",
        data={"project_id": project_id},
        headers=headers,
    )
    assert missing_file.status_code == 422

    missing_project = client.post(
        "/notes/quick-capture",
        files={"file": ("snap.jpg", b"jpeg-bytes", "image/jpeg")},
        headers=headers,
    )
    assert missing_project.status_code == 422


def test_quick_capture_preserves_metadata_but_ignores_workflow_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Quick capture extras"},
        headers=headers,
    ).json()["data"]["project_id"]

    response = client.post(
        "/notes/quick-capture",
        data={
            "project_id": project_id,
            "status": "committed",
            "transcribed_text": "should be ignored",
            "metadata": json.dumps({"source": "camera"}),
        },
        files={"file": ("snap.jpg", b"jpeg-bytes", "image/jpeg")},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    payload = response.json()["data"]
    assert payload["status"] == "staged"
    assert payload["transcribed_text"] is None
    assert payload["metadata"]["source"] == "camera"
    _assert_source_file_metadata(
        payload["metadata"],
        filename="snap.jpg",
        content_type="image/jpeg",
        size_bytes=len(b"jpeg-bytes"),
    )
