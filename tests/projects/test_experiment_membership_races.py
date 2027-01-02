"""Conflicting edits must leave the same valid record from either side of a link."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest


@pytest.fixture(
    params=["", pytest.param("postgres_", marks=pytest.mark.postgres)], ids=["sqlite", "postgres"]
)
def api(request):
    prefix = request.param
    client = request.getfixturevalue(prefix + "client")
    headers = request.getfixturevalue(prefix + "admin_auth_headers")

    def send(method, path, **fields):
        return client.request(method, path, headers=headers, json=fields or None)

    return send


def create(api, path, **fields):
    result = api("POST", path, **fields)
    assert result.status_code == 201, result.text
    return result.json()["data"]


def read(api, path):
    response = api("GET", path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def together(first, second):
    start = Barrier(2, timeout=10)

    def run(action):
        start.wait()
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return tuple(pool.map(run, (first, second)))


@pytest.fixture
def project(api):
    return create(api, "/projects", name="Concurrent membership")["project_id"]


def question(api, project, text):
    return create(
        api,
        "/questions",
        project_id=project,
        text=text,
        question_type="descriptive",
        status="active",
    )["question_id"]


@pytest.fixture
def primary(api, project):
    return question(api, project, "Which question is required?")


@pytest.fixture
def experiment(api, project, primary):
    return create(
        api, "/experiments", project_id=project, primary_question_id=primary, name="Original"
    )["experiment_id"]


@pytest.fixture
def session(api, project):
    return create(api, "/sessions", project_id=project, session_type="operational")["session_id"]


@pytest.fixture
def dataset(api, project, primary):
    other = question(api, project, "Which question can remain?")
    return create(
        api,
        "/datasets",
        project_id=project,
        primary_question_id=other,
        secondary_question_ids=[primary],
    )["dataset_id"]


def assert_membership(api, experiment, kind, member, linked):
    members = read(api, f"/experiments/{experiment}/{kind}s")
    assert [row[f"{kind}_id"] for row in members] == ([member] if linked else [])
    parents = read(api, f"/{kind}s/{member}/experiments")
    assert [row["experiment_id"] for row in parents] == ([experiment] if linked else [])


@pytest.mark.parametrize("kind", ["session", "dataset"])
def test_duplicate_adds_show_one_membership_in_both_directions(api, experiment, kind, request):
    member = request.getfixturevalue(kind)
    path = f"/experiments/{experiment}/{kind}s/{member}"
    replies = together(lambda: api("PUT", path), lambda: api("PUT", path))
    assert [r.status_code for r in replies] == [200, 200]
    assert_membership(api, experiment, kind, member, True)


def test_relinking_a_dataset_cannot_remove_a_concurrent_parent_question(
    api, experiment, dataset, primary
):
    path = f"/datasets/{dataset}"
    other = read(api, path)["primary_question_id"]
    added, edited = together(
        lambda: api("PUT", f"/experiments/{experiment}{path}"),
        lambda: api("PATCH", path, question_links=[{"question_id": other, "role": "primary"}]),
    )
    assert sorted([added.status_code, edited.status_code]) == [200, 422]
    linked = added.status_code == 200
    assert_membership(api, experiment, "dataset", dataset, linked)
    saved = read(api, path)
    assert saved["primary_question_id"] == other
    assert {link["question_id"] for link in saved["question_links"]} == (
        {other, primary} if linked else {other}
    )


@pytest.mark.parametrize("kind", ["session", "dataset"])
def test_deleted_member_cannot_be_added_and_a_new_member_cannot_be_deleted(
    api, experiment, kind, request
):
    member = request.getfixturevalue(kind)
    path = f"/{kind}s/{member}"
    added, deleted = together(
        lambda: api("PUT", f"/experiments/{experiment}{path}"),
        lambda: api("DELETE", path),
    )
    assert (added.status_code, deleted.status_code) in {(200, 422), (404, 200)}
    if added.status_code == 200:
        assert_membership(api, experiment, kind, member, True)
    else:
        assert read(api, f"/experiments/{experiment}/{kind}s") == []
        assert api("GET", path).status_code == 404


def test_session_cannot_be_promoted_to_a_different_experiment_question(
    api, project, experiment, session
):
    other = question(api, project, "Which unrelated question?")
    path = f"/sessions/{session}"
    added, promoted = together(
        lambda: api("PUT", f"/experiments/{experiment}{path}"),
        lambda: api("POST", f"{path}/promote", primary_question_id=other),
    )
    assert sorted([added.status_code, promoted.status_code]) == [200, 422]
    linked = added.status_code == 200
    assert_membership(api, experiment, "session", session, linked)
    saved = read(api, path)
    assert saved["session_type"] == ("operational" if linked else "scientific")
    assert saved["primary_question_id"] == (None if linked else other)


def test_new_experiment_cannot_lose_its_question(api, project, primary):
    path = f"/questions/{primary}"
    created, deleted = together(
        lambda: api(
            "POST", "/experiments", project_id=project, name="New", primary_question_id=primary
        ),
        lambda: api("DELETE", path),
    )
    assert (created.status_code, deleted.status_code) in {(201, 422), (404, 200)}
    records = read(api, "/experiments")
    if created.status_code == 201:
        assert [item["primary_question_id"] for item in records] == [primary]
        assert read(api, path)["question_id"] == primary
    else:
        assert records == []
        assert api("GET", path).status_code == 404


def test_renaming_during_close_keeps_both_edits(api, experiment):
    path = f"/experiments/{experiment}"
    replies = together(
        lambda: api("PATCH", path, name="Renamed"),
        lambda: api("PATCH", path, status="closed"),
    )
    assert [r.status_code for r in replies] == [200, 200]
    saved = read(api, path)
    assert saved["status"] == "closed"
    assert saved["closed_at"]
    assert saved["name"] == "Renamed"


def test_adding_a_session_never_reopens_a_closed_experiment(api, experiment, session):
    path = f"/experiments/{experiment}"
    added, closed = together(
        lambda: api("PUT", f"{path}/sessions/{session}"),
        lambda: api("PATCH", path, status="closed"),
    )
    assert closed.status_code == 200
    assert added.status_code in {200, 422}
    saved = read(api, path)
    assert saved["status"] == "closed"
    assert saved["closed_at"]
    assert_membership(api, experiment, "session", session, added.status_code == 200)
