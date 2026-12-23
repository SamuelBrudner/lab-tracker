from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api
from tests.support.concurrent_edits import pending_update


def test_api_update_is_visible_on_the_next_read() -> None:
    api = repository_backed_api()
    actor = make_actor()

    project = api.create_project("Pilot", actor=actor)
    updated = api.update_project(project.project_id, name="Full study", actor=actor)

    assert updated.name == "Full study"
    assert api.get_project(project.project_id).name == "Full study"


def test_project_edit_survives_a_fresh_request(client, admin_auth_headers):
    def request(method, path, **fields):
        response = client.request(method, path, headers=admin_auth_headers, json=fields or None)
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

    for description in ("Two cohorts", ""):
        request("PATCH", path, description=description)
        reloaded = request("GET", path)
        assert reloaded["description"] == description
        assert reloaded["name"] == "Full study"


@pytest.mark.parametrize(
    "collection, id_field, table",
    [("/projects", "project_id", "projects"), ("/groups", "group_id", "project_groups")],
)
@pytest.mark.parametrize("competing_action", ["edit", "rename", "delete"])
def test_delayed_rename_cannot_undo_another_request(
    client, admin_auth_headers, competing_action, collection, id_field, table
):
    client.headers.update(admin_auth_headers)
    created = client.post(collection, json={"name": "Pilot", "description": "Initial"})
    assert created.status_code == 201, created.text
    path = collection + "/" + created.json()["data"][id_field]

    def rename():
        return client.patch(path, json={"name": "Full study"})

    with pending_update(client.app.state.db_engine, table, rename) as delayed:
        if competing_action == "delete":
            assert client.delete(path).status_code == 200
            assert client.get(path).status_code == 404
        elif competing_action == "rename":
            assert client.patch(path, json={"name": "Phase two"}).status_code == 200
        else:
            assert client.patch(path, json={"description": "Revised"}).status_code == 200
            assert client.get(path).json()["data"]["description"] == "Revised"

    assert delayed.result().status_code == 409
    current = client.get(path)
    if competing_action == "delete":
        assert current.status_code == 404
    elif competing_action == "rename":
        assert current.json()["data"]["name"] == "Phase two"
    else:
        assert current.json()["data"]["description"] == "Revised"
        assert rename().status_code == 200
        saved = client.get(path).json()["data"]
        assert (saved["name"], saved["description"]) == ("Full study", "Revised")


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
