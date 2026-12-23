from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from tests.support.multipart import assert_source_file_metadata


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
    assert_source_file_metadata(
        multipart_payload["metadata"],
        filename="capture.txt",
        content_type="text/plain",
        content=b"raw-capture",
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
    assert {row["note_id"] for row in filtered_payload["data"]} == {multipart_payload["note_id"]}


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
    storage_root = Path(client.app.state.settings.note_storage_path)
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
    storage_root = Path(client.app.state.settings.note_storage_path)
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
    storage_root = Path(client.app.state.settings.note_storage_path)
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
