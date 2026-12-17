"""Safe resubmission when a browser misses a successful response."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from lab_tracker.app import create_app
from lab_tracker.auth import Role
from tests.support.accounts import register_test_user


def _create(client: TestClient, path: str, **fields: object) -> dict:
    response = client.post(path, json=fields)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def test_retry_after_restart_returns_the_saved_records(migrated_sqlite_database_url):
    with TestClient(create_app()) as client:
        headers = register_test_user(client, role=Role.ADMIN).headers
        client.headers.update(headers)
        project = _create(client, "/projects", name="Retry after restart")["project_id"]
        question = _create(
            client,
            "/questions",
            project_id=project,
            text="Why?",
            question_type="descriptive",
            status="active",
        )
        # An ID identifies one submission per kind of record.
        common = {"project_id": project, "client_capture_id": "submission-1"}
        session = {**common, "session_type": "operational"}
        dataset = {**common, "primary_question_id": question["question_id"]}
        started = _create(client, "/sessions", **session)
        staged = _create(client, "/datasets", **dataset)
        analysis = {
            **common,
            "dataset_ids": [staged["dataset_id"]],
            "code_version": "v1",
            "method_hash": "abc",
        }
        saved = _create(client, "/analyses", **analysis)

    with TestClient(create_app()) as client:
        client.headers.update(headers)
        for path, key, body, original in [
            ("/sessions", "session_id", session, started),
            ("/datasets", "dataset_id", dataset, staged),
            ("/analyses", "analysis_id", analysis, saved),
        ]:
            retry = client.post(path, json=body)
            assert retry.status_code == 200, retry.text
            assert retry.json()["data"][key] == original[key]
            listed = client.get(path, params={"project_id": project}).json()
            assert [row[key] for row in listed["data"]] == [original[key]]

        changed = client.post("/analyses", json={**analysis, "code_version": "v2"})
        assert changed.status_code == 409
        current = client.get(f"/analyses/{saved['analysis_id']}").json()["data"]
        assert current["code_version"] == "v1"
        another = _create(client, "/sessions", **(session | {"client_capture_id": "submission-2"}))
        assert another["session_id"] != started["session_id"]


@pytest.mark.parametrize(
    "client_fixture", ["client", pytest.param("postgres_client", marks=pytest.mark.postgres)]
)
def test_simultaneous_retries_start_one_session_and_cannot_restore_a_deleted_session(
    request, client_fixture
):
    client = request.getfixturevalue(client_fixture)
    client.headers.update(register_test_user(client, role=Role.ADMIN).headers)
    project = _create(client, "/projects", name="Concurrent requests")["project_id"]
    body = {"project_id": project, "session_type": "operational", "client_capture_id": "start"}
    ready = Barrier(2, timeout=10)

    def start():
        ready.wait()
        return client.post("/sessions", json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(start) for _ in range(2)]
        responses = [request.result() for request in requests]

    assert sorted(r.status_code for r in responses) == [200, 201]
    session_id = responses[0].json()["data"]["session_id"]
    assert responses[1].json()["data"]["session_id"] == session_id
    assert client.delete(f"/sessions/{session_id}").is_success
    assert client.post("/sessions", json=body).status_code == 404
    assert client.get("/sessions", params={"project_id": project}).json()["data"] == []


def test_retry_is_personal_and_requires_current_write_access(
    client: TestClient, admin_auth_headers: dict[str, str], viewer_user
):
    client.headers.update(admin_auth_headers)
    project = _create(client, "/projects", name="Shared access")["project_id"]
    members = f"/projects/{project}/members"
    _create(client, members, user_id=viewer_user.user_id, role="contributor")
    body = {"project_id": project, "session_type": "operational", "client_capture_id": "start"}
    first = _create(client, "/sessions", **body)
    second = client.post("/sessions", json=body, headers=viewer_user.headers)
    assert second.status_code == 201
    assert second.json()["data"]["session_id"] != first["session_id"]

    changed = client.patch(f"{members}/{viewer_user.user_id}", json={"role": "viewer"})
    assert changed.status_code == 200, changed.text
    denied = client.post("/sessions", json=body, headers=viewer_user.headers)
    assert denied.status_code == 403


def test_rejected_save_can_be_corrected_and_keys_are_local_to_each_project(
    client: TestClient, admin_auth_headers: dict[str, str]
):
    client.headers.update(admin_auth_headers)
    a, b = [_create(client, "/projects", name=name)["project_id"] for name in ("A", "B")]
    body = {"session_type": "operational", "client_capture_id": "first-run"}
    invalid = {**body, "project_id": a, "session_type": "scientific"}
    assert client.post("/sessions", json=invalid).status_code == 422

    first = _create(client, "/sessions", project_id=a, **body)
    second = _create(client, "/sessions", project_id=b, **body)
    assert first["session_id"] != second["session_id"]
    for project, record in [(a, first), (b, second)]:
        retry = client.post("/sessions", json={**body, "project_id": project})
        assert retry.status_code == 200
        assert retry.json()["data"]["session_id"] == record["session_id"]
