from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.models import encode_session_link_code
from tests.support.concurrent_edits import pending_update
from tests.support.project_graph import create_project
from tests.support.qr import scan_qr_url


def _create_question(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    *,
    text: str = "Which session route should be exercised?",
) -> str:
    response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": text,
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()["data"]["question_id"]


def _create_operational_session(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
) -> dict[str, Any]:
    response = client.post(
        "/sessions",
        json={"project_id": project_id, "session_type": "operational"},
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()["data"]


def test_session_list_filters_by_creator_and_start_time(
    client: TestClient, admin_auth_headers: dict[str, str], viewer_user
) -> None:
    project_id = create_project(client, admin_auth_headers, "Session activity")
    member = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": viewer_user.user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert member.status_code == 201, member.text

    def start(headers: dict[str, str], started_at: str) -> str:
        response = client.post(
            "/sessions",
            json={
                "project_id": project_id,
                "session_type": "operational",
                "started_at": started_at,
            },
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["data"]["session_id"]

    earlier = start(admin_auth_headers, "2025-06-01T09:00:00Z")
    later = start(viewer_user.headers, "2025-06-01T10:00:00Z")
    boundary = "2025-06-01T12:00:00+02:00"
    for filters, expected in (
        ({"created_by": viewer_user.user_id}, [later]),
        ({"since": boundary}, [later]),
        ({"until": boundary}, [earlier]),
        ({"created_by": viewer_user.user_id, "until": boundary}, []),
    ):
        response = client.get(
            "/sessions",
            params={"project_id": project_id, **filters},
            headers=admin_auth_headers,
        )
        assert response.status_code == 200, response.text
        assert [item["session_id"] for item in response.json()["data"]] == expected
        assert response.json()["meta"]["total"] == len(expected)


def test_session_output_pages_include_each_file_once(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project = create_project(client, admin_auth_headers, "Session files")
    session = _create_operational_session(client, admin_auth_headers, project)
    path = f"/sessions/{session['session_id']}/outputs"
    files = {}
    for label in ("east", "west"):
        filename = f"{label}.csv"
        saved = client.post(
            path,
            json={"file_path": filename, "checksum": f"sha256:{label}"},
            headers=admin_auth_headers,
        )
        assert saved.status_code == 201, saved.text
        files[saved.json()["data"]["output_id"]] = filename
    assert len(files) == 2

    seen = {}
    for offset, size in enumerate((1, 1, 0)):
        response = client.get(
            path, params={"limit": 1, "offset": offset}, headers=admin_auth_headers
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["meta"]["total"] == 2
        assert len(page["data"]) == size
        for row in page["data"]:
            seen[row["output_id"]] = row["file_path"]
    assert seen == files


def test_get_session_by_link_is_opaque_to_outsiders(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    scoped_project_member,
    viewer_user,
) -> None:
    session = _create_operational_session(
        client,
        admin_auth_headers,
        scoped_project_member.visible_project_id,
    )

    allowed = client.get(
        f"/sessions/by-link/{session['link_code']}",
        headers=scoped_project_member.member_headers,
    )
    denied = client.get(
        f"/sessions/by-link/{session['link_code']}",
        headers=viewer_user.headers,
    )
    missing = client.get(
        f"/sessions/by-link/{encode_session_link_code(uuid4())}",
        headers=viewer_user.headers,
    )

    assert allowed.status_code == 200
    assert allowed.json()["data"]["session_id"] == session["session_id"]
    assert denied.status_code == missing.status_code == 404
    assert (
        denied.json()
        == missing.json()
        == {
            "error": {
                "code": "not_found",
                "message": "Session does not exist.",
                "issues": None,
            }
        }
    )


def test_session_capture_link_opens_capture_with_the_session_preselected(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    scoped_project_member,
    viewer_user,
) -> None:
    project_id = scoped_project_member.visible_project_id
    session = _create_operational_session(client, admin_auth_headers, project_id)

    allowed = client.get(
        f"/sessions/{session['session_id']}/capture-link",
        headers=scoped_project_member.member_headers,
    )
    assert allowed.status_code == 200
    payload = allowed.json()["data"]
    assert payload["session_id"] == session["session_id"]
    assert payload["project_id"] == project_id
    scanned = scan_qr_url(payload["capture_qr_svg"])
    assert scanned == payload["capture_url"]
    link = urlsplit(scanned)
    assert link.scheme in {"http", "https"} and link.hostname
    assert link.path == "/app/capture"
    assert parse_qs(link.query) == {
        "project_id": [project_id],
        "session_id": [session["session_id"]],
    }

    # Outsiders get the same opaque 404 as any other session read.
    denied = client.get(
        f"/sessions/{session['session_id']}/capture-link",
        headers=viewer_user.headers,
    )
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "not_found"


def test_session_capture_link_honors_base_url_override(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers, "Capture link base URL")
    session = _create_operational_session(client, admin_auth_headers, project_id)
    client.app.state.settings.base_url = "https://lab.example.com"
    try:
        response = client.get(
            f"/sessions/{session['session_id']}/capture-link",
            headers=admin_auth_headers,
        )
    finally:
        client.app.state.settings.base_url = ""
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["capture_url"].startswith("https://lab.example.com/app/capture?")
    assert scan_qr_url(data["capture_qr_svg"], width=224) == data["capture_url"]


@pytest.mark.parametrize("competing_action", ["promote", "delete"])
def test_delayed_close_cannot_undo_a_promotion_or_restore_a_deleted_session(
    client, admin_auth_headers, competing_action
):
    headers = admin_auth_headers
    project = create_project(client, headers, "Concurrent session edits")
    question = _create_question(client, headers, project)
    session = _create_operational_session(client, headers, project)
    path = f"/sessions/{session['session_id']}"

    def close():
        return client.patch(path, json={"status": "closed"}, headers=headers)

    with pending_update(client.app.state.db_engine, "sessions", close) as delayed:
        if competing_action == "delete":
            assert client.delete(path, headers=headers).status_code == 200
            assert client.get(path, headers=headers).status_code == 404
        else:
            promoted = client.post(
                f"{path}/promote", json={"primary_question_id": question}, headers=headers
            )
            assert promoted.status_code == 200, promoted.text

    assert delayed.result().status_code == 409
    current = client.get(path, headers=headers)
    if competing_action == "delete":
        assert current.status_code == 404
    else:
        assert current.json()["data"]["primary_question_id"] == question
        assert close().status_code == 200
        closed = client.get(path, headers=headers).json()["data"]
        assert closed["status"] == "closed"
        assert closed["session_type"] == "scientific"
        assert closed["primary_question_id"] == question


def test_promote_operational_session_to_scientific_over_http(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers, "HTTP session promote")
    question_id = _create_question(client, admin_auth_headers, project_id)
    session = _create_operational_session(client, admin_auth_headers, project_id)

    response = client.post(
        f"/sessions/{session['session_id']}/promote",
        json={"primary_question_id": question_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["session_id"] == session["session_id"]
    assert payload["session_type"] == "scientific"
    assert payload["primary_question_id"] == question_id


@pytest.mark.parametrize("status", [None, "staged", "committed"])
def test_promote_operational_session_to_dataset_over_http(
    status: str | None,
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers, "HTTP session dataset")
    question_id = _create_question(client, admin_auth_headers, project_id)
    session = _create_operational_session(client, admin_auth_headers, project_id)
    secondary = _create_question(client, admin_auth_headers, project_id, text="Any drift?")
    note = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Calibration log",
            "targets": [{"entity_type": "session", "entity_id": session["session_id"]}],
        },
        headers=admin_auth_headers,
    )
    assert note.status_code == 201, note.text
    note_id = note.json()["data"]["note_id"]
    outputs = [
        ("sessions/run-001.nwb", "sha256:session-output", 128),
        ("sessions/times.csv", "sha256:timestamps", 54),
    ]
    for path, checksum, size in outputs:
        output = client.post(
            f"/sessions/{session['session_id']}/outputs",
            json={"file_path": path, "checksum": checksum, "size_bytes": size},
            headers=admin_auth_headers,
        )
        assert output.status_code == 201, output.text

    response = client.post(
        f"/sessions/{session['session_id']}/promote-to-dataset",
        json={
            "primary_question_id": question_id,
            **({"status": status} if status else {}),
            "secondary_question_ids": [secondary],
            "commit_manifest": {
                "metadata": {"source": "session-route-test"},
                "note_ids": [note_id],
            },
        },
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    dataset = response.json()["data"]
    assert dataset["project_id"] == project_id
    assert dataset["status"] == (status or "committed")
    assert dataset["commit_manifest"]["source_session_id"] == session["session_id"]
    assert dataset["commit_manifest"]["metadata"] == {"source": "session-route-test"}
    reloaded = client.get(
        f"/datasets/{dataset['dataset_id']}",
        headers=admin_auth_headers,
    )
    assert reloaded.status_code == 200
    saved = reloaded.json()["data"]
    assert saved["status"] == (status or "committed")
    files = saved["commit_manifest"]["files"]
    assert sorted((f["path"], f["checksum"], f["size_bytes"]) for f in files) == outputs
    assert all(f["file_id"] is None for f in files)
    assert saved["commit_manifest"]["note_ids"] == [note_id]
    # Links are a set. The create and read routes can return them in different orders.
    for manifest in (saved["commit_manifest"], dataset["commit_manifest"]):
        manifest["question_links"].sort(key=lambda link: link["question_id"])
    assert saved["commit_manifest"] == dataset["commit_manifest"]
    assert sorted(
        (link["question_id"], link["role"]) for link in saved["question_links"]
    ) == sorted([(question_id, "primary"), (secondary, "secondary")])


def test_delete_session_rejects_promoted_dataset_source(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers, "HTTP session source guard")
    question_id = _create_question(client, admin_auth_headers, project_id)
    session = _create_operational_session(client, admin_auth_headers, project_id)
    output = client.post(
        f"/sessions/{session['session_id']}/outputs",
        json={
            "file_path": "sessions/guarded-run.nwb",
            "checksum": "sha256:guarded-session-output",
        },
        headers=admin_auth_headers,
    )
    assert output.status_code == 201
    promoted = client.post(
        f"/sessions/{session['session_id']}/promote-to-dataset",
        json={"primary_question_id": question_id},
        headers=admin_auth_headers,
    )
    assert promoted.status_code == 201
    assert promoted.json()["data"]["status"] == "committed"

    delete_response = client.delete(
        f"/sessions/{session['session_id']}",
        headers=admin_auth_headers,
    )
    lookup_response = client.get(
        f"/sessions/{session['session_id']}",
        headers=admin_auth_headers,
    )

    assert delete_response.status_code == 422
    assert "non-staged datasets reference" in delete_response.json()["error"]["message"]
    assert lookup_response.status_code == 200


def test_session_close_and_edits_compare_actual_instants(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    headers = admin_auth_headers
    project_id = create_project(client, headers, "Session timing")
    session = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
            "started_at": "2020-01-01T10:00:00Z",
        },
        headers=headers,
    ).json()["data"]
    path = f"/sessions/{session['session_id']}"
    for invalid_end in ("2020-01-01T11:00:00+02:00", "2020-01-01T11:00:00"):
        rejected = client.patch(
            path, json={"status": "closed", "ended_at": invalid_end}, headers=headers
        )
        assert rejected.status_code == 422
        assert client.get(path, headers=headers).json()["data"] == session

    closed = client.patch(
        path, json={"status": "closed", "ended_at": "2020-01-01T09:00:00-02:00"}, headers=headers
    )
    assert closed.status_code == 200
    assert closed.json()["data"]["ended_at"] == "2020-01-01T11:00:00Z"
    edit = client.patch(path, json={"ended_at": "2020-01-01T09:00:00Z"}, headers=headers)
    assert edit.status_code == 422
    assert client.get(path, headers=headers).json()["data"] == closed.json()["data"]


def test_auto_close_handles_a_client_clock_ahead_of_the_server(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    headers = admin_auth_headers
    project_id = create_project(client, headers, "Clock skew")
    start = datetime.now(timezone.utc) + timedelta(minutes=2)
    session = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
            "started_at": start.isoformat(),
        },
        headers=headers,
    ).json()["data"]
    path = f"/sessions/{session['session_id']}"
    closed = client.patch(path, json={"status": "closed"}, headers=headers)
    assert closed.status_code == 200
    saved = client.get(path, headers=headers).json()["data"]
    assert datetime.fromisoformat(saved["ended_at"].replace("Z", "+00:00")) >= start


def test_close_and_delete_session_over_http(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers, "HTTP close delete")
    session_to_close = _create_operational_session(client, admin_auth_headers, project_id)
    session_to_delete = _create_operational_session(client, admin_auth_headers, project_id)

    close_response = client.patch(
        f"/sessions/{session_to_close['session_id']}",
        json={"status": "closed"},
        headers=admin_auth_headers,
    )
    delete_response = client.delete(
        f"/sessions/{session_to_delete['session_id']}",
        headers=admin_auth_headers,
    )
    deleted_lookup = client.get(
        f"/sessions/{session_to_delete['session_id']}",
        headers=admin_auth_headers,
    )

    assert close_response.status_code == 200
    closed = close_response.json()["data"]
    assert closed["status"] == "closed"
    assert closed["ended_at"] is not None
    assert delete_response.status_code == 200
    assert delete_response.json()["data"]["session_id"] == session_to_delete["session_id"]
    assert deleted_lookup.status_code == 404


def test_session_lifecycle_routes_reject_non_member(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    viewer_user,
) -> None:
    project_id = create_project(client, admin_auth_headers, "HTTP session denied")
    question_id = _create_question(client, admin_auth_headers, project_id)
    session = _create_operational_session(client, admin_auth_headers, project_id)

    denied_read = client.get(
        f"/sessions/by-link/{session['link_code']}",
        headers=viewer_user.headers,
    )
    assert denied_read.status_code == 404
    assert denied_read.json()["error"]["message"] == "Session does not exist."

    requests: list[Callable[[], Any]] = [
        lambda: client.post(
            f"/sessions/{session['session_id']}/promote",
            json={"primary_question_id": question_id},
            headers=viewer_user.headers,
        ),
        lambda: client.post(
            f"/sessions/{session['session_id']}/promote-to-dataset",
            json={"primary_question_id": question_id},
            headers=viewer_user.headers,
        ),
        lambda: client.patch(
            f"/sessions/{session['session_id']}",
            json={"status": "closed"},
            headers=viewer_user.headers,
        ),
        lambda: client.delete(
            f"/sessions/{session['session_id']}",
            headers=viewer_user.headers,
        ),
    ]

    for request in requests:
        response = request()
        assert response.status_code == 403
        assert response.json()["error"]["message"] == "Project access required."
