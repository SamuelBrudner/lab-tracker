from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lab_tracker.auth import Role
from tests.support.accounts import register_test_user
from tests.support.database import fail_next_commit
from tests.support.project_graph import ProjectRecords


@pytest.fixture()
def records(client: TestClient, admin_auth_headers: dict[str, str]) -> ProjectRecords:
    client.headers.update(admin_auth_headers)
    return ProjectRecords(client, admin_auth_headers, "CRUD Integration")


def _read(client: TestClient, path: str):
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_project_edit_is_visible_in_the_list_and_detail(client, records):
    path = f"/projects/{records.project_id}"
    updated = client.patch(path, json={"description": "updated"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["description"] == "updated"

    [listed] = records.page("/projects", total=1)
    assert listed["project_id"] == records.project_id
    for project in [listed, _read(client, path)]:
        assert project["name"] == "CRUD Integration"
        assert project["description"] == "updated"


def test_question_edit_persists_text_and_status(client, records):
    question = records.create(
        "/questions", text="Does the integration path persist?", question_type="descriptive"
    )
    path = f"/questions/{question['question_id']}"
    fields = {"status": "active", "text": "Does the database-backed API persist?"}
    updated = client.patch(path, json=fields)
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["status"] == "active"

    [listed] = records.page("/questions", total=1, project_id=records.project_id)
    assert listed["question_id"] == question["question_id"]
    for saved in [listed, _read(client, path)]:
        assert saved["project_id"] == records.project_id
        assert saved["text"] == fields["text"]
        assert saved["status"] == "active"


def test_committed_dataset_protects_its_question_until_project_deletion(client, records):
    question_id = records.question("Does committed evidence protect this question?")
    dataset_id = records.dataset(question_id)
    dataset_path = f"/datasets/{dataset_id}"
    question_path = f"/questions/{question_id}"
    upload = client.post(
        f"{dataset_path}/files",
        files={"file": ("data.bin", b"integration-test-data", "application/octet-stream")},
    )
    assert upload.status_code == 201, upload.text
    updated = client.patch(dataset_path, json={"status": "committed"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["status"] == "committed"

    [listed] = records.page("/datasets", total=1, project_id=records.project_id)
    assert listed["dataset_id"] == dataset_id
    assert listed["status"] == "committed"
    assert client.delete(dataset_path).status_code == 422
    assert client.delete(question_path).status_code == 422
    saved = _read(client, dataset_path)
    assert saved["project_id"] == records.project_id
    assert saved["status"] == "committed"
    assert saved["primary_question_id"] == question_id
    assert _read(client, question_path)["project_id"] == records.project_id

    project_path = f"/projects/{records.project_id}"
    deleted = client.delete(project_path)
    assert deleted.status_code == 200, deleted.text
    for path in [project_path, question_path, dataset_path]:
        assert client.get(path).status_code == 404


def test_staged_dataset_can_be_removed_before_its_question(client, records):
    question_id = records.question("Can staged records still be deleted?")
    dataset_id = records.dataset(question_id)
    for path in [f"/datasets/{dataset_id}", f"/questions/{question_id}"]:
        deleted = client.delete(path)
        assert deleted.status_code == 200, deleted.text
        assert client.get(path).status_code == 404


def test_note_edit_normalizes_metadata_and_deletion_removes_it_from_the_list(client, records):
    note_id = records.create("/notes", raw_content="capture log")["note_id"]
    path = f"/notes/{note_id}"
    updated = client.patch(
        path,
        json={
            "transcribed_text": "transcribed capture",
            "metadata": {"source": "integration", "run": 7, "verified": True, "score": 1.5},
        },
    )
    assert updated.status_code == 200, updated.text
    [listed] = records.page("/notes", total=1, project_id=records.project_id)
    assert listed["note_id"] == note_id
    for saved in [updated.json()["data"], _read(client, path)]:
        assert saved["project_id"] == records.project_id
        assert saved["transcribed_text"] == "transcribed capture"
        assert saved["metadata"] == {
            "source": "integration",
            "run": "7",
            "verified": "True",
            "score": "1.5",
        }

    deleted = client.delete(path)
    assert deleted.status_code == 200, deleted.text
    assert client.get(path).status_code == 404
    assert records.page("/notes", total=0, project_id=records.project_id) == []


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

    changes = {
        "environment_hash": "env-1",
        "claims": [{"statement": "Signal is stable", "confidence": 0.8, "status": "supported"}],
        "visualizations": [
            {
                "viz_type": "line",
                "file_path": "figs/signal.png",
                "related_claim_ids": ["11111111-1111-1111-1111-111111111111"],
            }
        ],
    }
    endpoint = f"/analyses/{analysis_id}/commit"
    commit_response = client.post(endpoint, json=changes, headers=headers)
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

    # Fix the broken reference and retry the same commit. Independent requests
    # must see the committed analysis and exactly one copy of both new records.
    changes["visualizations"][0].pop("related_claim_ids")
    retry = client.post(endpoint, json=changes, headers=headers)
    assert retry.is_success, retry.text
    detail = client.get(f"/analyses/{analysis_id}", headers=headers)
    assert detail.json()["data"]["status"] == "committed"
    for resource, field, expected in [
        ("claims", "statement", "Signal is stable"),
        ("visualizations", "file_path", "figs/signal.png"),
    ]:
        listed = client.get(f"/{resource}", params={"analysis_id": analysis_id}, headers=headers)
        assert listed.status_code == 200, listed.text
        assert [record[field] for record in listed.json()["data"]] == [expected]


def test_note_multipart_upload_cleans_up_raw_asset_when_request_commit_fails(app, monkeypatch):
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = register_test_user(client, role=Role.ADMIN).headers
        project_id = client.post(
            "/projects",
            json={"name": "Multipart note upload rollback"},
            headers=headers,
        ).json()["data"]["project_id"]
        storage_root = Path(client.app.state.settings.note_storage_path)

        fail_next_commit(monkeypatch)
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
        headers = register_test_user(client, role=Role.ADMIN).headers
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
        storage_root = Path(client.app.state.settings.note_storage_path)
        before = sorted(path.name for path in storage_root.iterdir())
        assert len(before) == 1

        fail_next_commit(monkeypatch)
        response = client.delete(f"/notes/{note_id}", headers=headers)

        assert response.status_code == 500
        after = sorted(path.name for path in storage_root.iterdir())
        assert after == before

        loaded = client.get(f"/notes/{note_id}", headers=headers)
        assert loaded.status_code == 200
        downloaded = client.get(f"/notes/{note_id}/raw", headers=headers)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == b"rollback-note"
