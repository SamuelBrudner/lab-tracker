from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.support.project_graph import create_project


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


def test_note_search_pages_only_matching_notes_in_the_selected_project(client, admin_auth_headers):
    project = create_project(client, admin_auth_headers, "Selected")
    other = create_project(client, admin_auth_headers, "Another accessible project")

    def add_note(project_id, text):
        response = client.post(
            "/notes",
            headers=admin_auth_headers,
            json={"project_id": project_id, "raw_content": text},
        )
        assert response.status_code == 201, response.text
        return response.json()["data"]["note_id"]

    first = add_note(project, "Pilot setup")
    add_note(other, "Pilot elsewhere")
    second = add_note(project, "Pilot measurements")
    add_note(project, "Follow-up")
    third = add_note(project, "Pilot results")

    for offset, expected in enumerate(([first], [second], [third], [])):
        result = client.get(
            "/search",
            params={
                "q": "pilot",
                "project_id": project,
                "include": "notes",
                "limit": 1,
                "offset": offset,
            },
            headers=admin_auth_headers,
        )
        assert result.status_code == 200, result.text
        page = result.json()
        assert [note["note_id"] for note in page["data"]["notes"]] == expected
        assert page["meta"]["notes_count"] == len(expected)


def test_search_endpoint_applies_offset_after_project_access_scope(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    scoped_project_member,
):
    viewer_headers = scoped_project_member.member_headers
    project_id = scoped_project_member.visible_project_id
    hidden_project_id = scoped_project_member.hidden_project_id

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
    assert [item["text"] for item in payload["data"]["questions"]] == ["Scoped baseline question 1"]
    assert payload["data"]["notes"] == []
    assert payload["meta"]["questions_count"] == 1
    assert payload["meta"]["notes_count"] == 0


def test_question_list_search_and_q_return_the_same_page(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project_id = create_project(client, admin_auth_headers, "Question search")

    def ask(text):
        response = client.post(
            "/questions",
            json={"project_id": project_id, "text": text, "question_type": "descriptive"},
            headers=admin_auth_headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["data"]["question_id"]

    ask("Baseline first")
    ask("Unrelated question")
    second = ask("Baseline second")
    ask("Baseline third")

    for parameter in ("search", "q"):
        response = client.get(
            "/questions",
            params={"project_id": project_id, parameter: "baseline", "limit": 1, "offset": 1},
            headers=admin_auth_headers,
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["meta"]["total"] == 3, parameter
        assert [row["question_id"] for row in page["data"]] == [second], parameter


def test_search_include_accepts_known_kinds_and_rejects_unknown_tokens(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project_id = create_project(client, admin_auth_headers, "Search include project")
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
    project_id = create_project(client, admin_auth_headers, "Search empty include project")

    response = client.get(
        "/search",
        params={"q": "sentinel", "project_id": project_id, "include": include},
        headers=admin_auth_headers,
    )

    assert response.status_code == 422
    assert "questions" in response.json()["error"]["message"]
