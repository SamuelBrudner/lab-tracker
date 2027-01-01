"""Two editors working in the same project must see one consistent history."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from lab_tracker.auth import Role
from tests.support.accounts import register_test_user


@pytest.fixture
def questions(client, admin_auth_headers):
    return create_questions(client, admin_auth_headers)


def create_questions(client, admin_auth_headers):
    project = client.post(
        "/projects", json={"name": "Concurrent questions"}, headers=admin_auth_headers
    ).json()["data"]

    def create(text):
        response = client.post(
            "/questions",
            json={
                "project_id": project["project_id"],
                "text": text,
                "question_type": "descriptive",
                "status": "active",
            },
            headers=admin_auth_headers,
        )
        assert response.status_code == 201, response.text
        return response.json()["data"]["question_id"]

    return create("First?"), create("Second?")


def together(*actions):
    ready = Barrier(len(actions), timeout=10)

    def run(action):
        ready.wait()
        return action()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        return list(pool.map(run, actions))


def test_opposite_edits_cannot_make_questions_each_others_parents(
    client, admin_auth_headers, questions
):
    first, second = questions

    def move(child, parent):
        return client.patch(
            f"/questions/{child}",
            json={"parent_question_ids": [parent]},
            headers=admin_auth_headers,
        )

    replies = together(lambda: move(first, second), lambda: move(second, first))
    assert sorted(r.status_code for r in replies) == [200, 422]
    for child, parent, result in ((first, second, replies[0]), (second, first, replies[1])):
        path = f"/questions/{child}"
        latest = client.get(path, headers=admin_auth_headers).json()["data"]
        assert latest["parent_question_ids"] == ([parent] if result.status_code == 200 else [])
        history = client.get(f"{path}/versions", headers=admin_auth_headers).json()["data"]
        assert len(history) == (2 if result.status_code == 200 else 1)


def test_both_edits_survive_a_rename_during_reparenting(client, admin_auth_headers, questions):
    child, parent = questions
    path = f"/questions/{child}"

    def patch(**changes):
        return client.patch(path, json=changes, headers=admin_auth_headers)

    replies = together(lambda: patch(text="Renamed?"), lambda: patch(parent_question_ids=[parent]))
    for response in replies:
        assert response.status_code == 200, response.text
    latest = client.get(path, headers=admin_auth_headers).json()["data"]
    assert latest["text"] == "Renamed?"
    assert latest["parent_question_ids"] == [parent]
    history = client.get(f"{path}/versions", headers=admin_auth_headers).json()["data"]
    assert len(history) == 3
    assert history[-1]["snapshot"]["text"] == "Renamed?"
    assert history[-1]["snapshot"]["parent_question_ids"] == [parent]


def test_one_replacement_is_visible_after_competing_refactors(
    client, admin_auth_headers, questions
):
    source, _ = questions
    path = f"/questions/{source}"

    def replace(text):
        return client.post(
            f"{path}/refactor",
            json={
                "replacement": {
                    "text": text,
                    "question_type": "descriptive",
                    "status": "active",
                },
                "reason": "Narrow the question",
            },
            headers=admin_auth_headers,
        )

    replies = together(lambda: replace("When?"), lambda: replace("Where?"))
    assert sorted(r.status_code for r in replies) == [201, 422]
    saved = next(r for r in replies if r.status_code == 201)
    winner = saved.json()["data"]["replacement_question"]
    latest = client.get(path, headers=admin_auth_headers).json()["data"]
    assert latest["superseded_by_question_id"] == winner["question_id"]
    [refactor] = client.get(f"{path}/refactors", headers=admin_auth_headers).json()["data"]
    assert refactor["replacement_question_id"] == winner["question_id"]
    listing = client.get("/questions", headers=admin_auth_headers).json()["data"]
    assert [q["text"] for q in listing if q["supersedes_question_id"] == source] == [winner["text"]]


@pytest.mark.parametrize(
    "backend",
    ["client", pytest.param("postgres_client", marks=pytest.mark.postgres)],
    ids=["sqlite", "postgres"],
)
def test_creating_a_child_and_deleting_its_parent_cannot_both_succeed(request, backend):
    client = request.getfixturevalue(backend)
    admin_auth_headers = register_test_user(client, role=Role.ADMIN).headers
    parent, _ = create_questions(client, admin_auth_headers)
    path = f"/questions/{parent}"
    project = client.get(path, headers=admin_auth_headers).json()["data"]["project_id"]
    new_child = {
        "project_id": project,
        "text": "Child?",
        "question_type": "descriptive",
        "parent_question_ids": [parent],
    }
    created, deleted = together(
        lambda: client.post("/questions", json=new_child, headers=admin_auth_headers),
        lambda: client.delete(path, headers=admin_auth_headers),
    )
    assert (created.status_code, deleted.status_code) in {(201, 422), (404, 200)}
    listing = client.get("/questions", headers=admin_auth_headers).json()["data"]
    children = [q for q in listing if q["text"] == "Child?"]
    if created.status_code == 201:
        assert [q["parent_question_ids"] for q in children] == [[parent]]
        assert client.get(path, headers=admin_auth_headers).status_code == 200
    else:
        assert children == []
        assert client.get(path, headers=admin_auth_headers).status_code == 404
