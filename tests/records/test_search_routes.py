from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_search_returns_matching_questions_and_notes_only_in_the_selected_project(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    def post(path, **fields):
        response = client.post(path, json=fields, headers=admin_auth_headers)
        assert response.status_code == 201, response.text
        return response.json()["data"]

    project = post("/projects", name="Selected")["project_id"]
    other = post("/projects", name="Also accessible")["project_id"]

    def add_pair(project_id, topic):
        question = post(
            "/questions",
            project_id=project_id,
            text=f"What is the {topic} distribution?",
            question_type="descriptive",
        )
        note = post(
            "/notes", project_id=project_id, raw_content=f"Meeting notes on {topic} controls"
        )
        return question["question_id"], note["note_id"]

    question_id, note_id = add_pair(project, "baseline")
    add_pair(project, "follow-up")
    add_pair(other, "baseline")

    response = client.get(
        "/search",
        params={"q": "baseline", "project_id": project},
        headers=admin_auth_headers,
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert [item["question_id"] for item in payload["questions"]] == [question_id]
    assert [item["note_id"] for item in payload["notes"]] == [note_id]


def test_search_endpoint_applies_offset_after_project_access_scope(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    viewer = client.post(
        "/auth/register",
        json={"username": "search-viewer", "password": "secret"},
    )
    assert viewer.status_code == 201
    viewer_headers = _auth_headers(viewer.json()["data"]["access_token"])

    project_response = client.post(
        "/projects",
        json={"name": "Scoped search project", "description": ""},
        headers=admin_auth_headers,
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["data"]["project_id"]

    hidden_project_response = client.post(
        "/projects",
        json={"name": "Hidden search project", "description": ""},
        headers=admin_auth_headers,
    )
    assert hidden_project_response.status_code == 201
    hidden_project_id = hidden_project_response.json()["data"]["project_id"]

    add_viewer = client.post(
        f"/projects/{project_id}/members",
        json={"username": "search-viewer", "role": "viewer"},
        headers=admin_auth_headers,
    )
    assert add_viewer.status_code == 201

    for index in range(3):
        response = client.post(
            "/questions",
            json={
                "project_id": project_id,
                "text": f"Scoped baseline question {index}",
                "question_type": "descriptive",
            },
            headers=admin_auth_headers,
        )
        assert response.status_code == 201

    hidden_response = client.post(
        "/questions",
        json={
            "project_id": hidden_project_id,
            "text": "Scoped baseline hidden question",
            "question_type": "descriptive",
        },
        headers=admin_auth_headers,
    )
    assert hidden_response.status_code == 201

    search_response = client.get(
        "/search",
        params={"q": "baseline", "include": "questions", "limit": 1, "offset": 1},
        headers=viewer_headers,
    )
    assert search_response.status_code == 200
    payload = search_response.json()
    assert [item["text"] for item in payload["data"]["questions"]] == [
        "Scoped baseline question 1"
    ]
    assert payload["data"]["notes"] == []
    assert payload["meta"]["questions_count"] == 1
    assert payload["meta"]["notes_count"] == 0


def test_question_list_search_uses_database_filtering_and_pagination(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project_response = client.post(
        "/projects",
        json={"name": "Question search project", "description": ""},
        headers=admin_auth_headers,
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["data"]["project_id"]

    for index in range(3):
        response = client.post(
            "/questions",
            json={
                "project_id": project_id,
                "text": f"Baseline question {index}",
                "question_type": "descriptive",
            },
            headers=admin_auth_headers,
        )
        assert response.status_code == 201

    response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Unrelated question",
            "question_type": "descriptive",
        },
        headers=admin_auth_headers,
    )
    assert response.status_code == 201

    search_response = client.get(
        "/questions",
        params={"project_id": project_id, "search": "baseline", "limit": 1, "offset": 1},
        headers=admin_auth_headers,
    )
    assert search_response.status_code == 200
    payload = search_response.json()
    assert payload["meta"]["total"] == 3
    assert len(payload["data"]) == 1
    assert payload["data"][0]["text"] == "Baseline question 1"


def test_search_include_accepts_known_kinds_and_rejects_unknown_tokens(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project_id = client.post(
        "/projects",
        json={"name": "Search include project", "description": ""},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    note_response = client.post(
        "/notes",
        json={"project_id": project_id, "raw_content": "include filter sentinel"},
        headers=admin_auth_headers,
    )
    assert note_response.status_code == 201

    question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which sentinel matched?",
            "question_type": "descriptive",
        },
        headers=admin_auth_headers,
    )
    assert question.status_code == 201, question.text
    question_id = question.json()["data"]["question_id"]
    note_id = note_response.json()["data"]["note_id"]
    for include, question_ids, note_ids in (
        (None, [question_id], [note_id]),
        (" Notes, ", [], [note_id]),
        ("questions", [question_id], []),
    ):
        params = {"q": "sentinel", "project_id": project_id}
        if include is not None:
            params["include"] = include
        result = client.get("/search", params=params, headers=admin_auth_headers)
        assert result.status_code == 200, result.text
        data = result.json()["data"]
        assert [q["question_id"] for q in data["questions"]] == question_ids
        assert [n["note_id"] for n in data["notes"]] == note_ids
        assert result.json()["meta"]["questions_count"] == len(question_ids)
        assert result.json()["meta"]["notes_count"] == len(note_ids)

    # A typo such as the singular "note" used to return an empty 200, which
    # reads as "no matches" instead of "bad filter".
    misspelled = client.get(
        "/search",
        params={"q": "sentinel", "project_id": project_id, "include": "note"},
        headers=admin_auth_headers,
    )
    assert misspelled.status_code == 422
    message = misspelled.json()["error"]["message"]
    assert "note" in message
    assert "questions" in message and "notes" in message


@pytest.mark.parametrize("include", [",", " ", " , "])
def test_search_include_rejects_separator_only_values(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    include: str,
):
    project_id = client.post(
        "/projects",
        json={"name": "Search empty include project", "description": ""},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]

    response = client.get(
        "/search",
        params={"q": "sentinel", "project_id": project_id, "include": include},
        headers=admin_auth_headers,
    )

    assert response.status_code == 422
    assert "questions" in response.json()["error"]["message"]
