from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient


def _upload_raw_note(
    client: TestClient,
    headers: dict[str, str],
    content: bytes,
) -> str:
    project_id = client.post(
        "/projects",
        json={"name": "Raw download streaming"},
        headers=headers,
    ).json()["data"]["project_id"]
    response = client.post(
        "/notes/upload-file",
        data={"project_id": project_id},
        files={"file": ("capture.bin", content, "application/octet-stream")},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["note_id"]


def test_binary_raw_download_streams_without_loading_the_whole_asset(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = b"0123456789" * 50_000
    note_id = _upload_raw_note(client, admin_auth_headers, content)
    storage = client.app.state.raw_note_storage

    def fail_whole_read(_storage_id):  # noqa: ANN001, ANN202
        raise AssertionError("binary downloads must stream, not read the whole asset")

    monkeypatch.setattr(storage, "read", fail_whole_read)

    response = client.get(f"/notes/{note_id}/raw", headers=admin_auth_headers)

    assert response.status_code == 200, response.text
    assert response.content == content
    assert response.headers["content-length"] == str(len(content))
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="capture.bin"'


def test_binary_raw_download_of_missing_blob_is_not_found_before_streaming(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    note_id = _upload_raw_note(client, admin_auth_headers, b"raw-capture")
    storage_root = client.app.state.raw_note_storage._base_path
    for blob in storage_root.iterdir():
        blob.unlink()

    response = client.get(f"/notes/{note_id}/raw", headers=admin_auth_headers)

    assert response.status_code == 404, response.text
    assert response.json()["error"]["message"] == "Raw note content not found."


def test_json_raw_download_keeps_base64_envelope(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    note_id = _upload_raw_note(client, admin_auth_headers, b"raw-capture")

    response = client.get(
        f"/notes/{note_id}/raw",
        headers={**admin_auth_headers, "Accept": "application/json"},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert base64.b64decode(data["content_base64"]) == b"raw-capture"
    assert data["size_bytes"] == len(b"raw-capture")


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
