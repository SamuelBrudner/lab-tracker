from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from tests.support.multipart import assert_source_file_metadata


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
        assert_source_file_metadata(
            payload["metadata"],
            filename=filename,
            content_type=content_type,
            content=content,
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
    assert_source_file_metadata(
        payload["metadata"],
        filename="snap.jpg",
        content_type="image/jpeg",
        content=b"jpeg-bytes",
    )
