"""Check the records an assistant receives through the registered MCP tools."""

import pytest

from lab_tracker.auth import Role
from tests.support.accounts import register_test_user
from tests.support.project_graph import (
    ProjectRecords,
    create_project,
    create_question_lineage,
    create_record,
    create_result,
    two_results,
)

pytestmark = pytest.mark.feature_reads


@pytest.mark.parametrize(
    "collection, key, link",
    [
        ("analyses", "analysis_id", "question_id"),
        ("analyses", "analysis_id", "dataset_id"),
        ("claims", "claim_id", "dataset_id"),
        ("claims", "claim_id", "analysis_id"),
        ("visualizations", "viz_id", "analysis_id"),
        ("visualizations", "viz_id", "claim_id"),
    ],
)
def test_read_tools_follow_the_selected_chain_of_evidence(
    client, admin_auth_headers, ask, collection, key, link
):
    project, east, west = two_results(client, admin_auth_headers)
    for side in (east, west):
        result = ask(f"lab_tracker_list_{collection}", project_id=project, **{link: side[link]})
        assert [row[key] for row in result["data"]] == [side[key]]
        assert result["meta"]["total"] == 1


def test_descendants_follow_the_replacement_and_keep_their_immediate_parent(
    client, admin_auth_headers, ask
):
    ids = create_question_lineage(client, admin_auth_headers)
    project = ids["project_id"]
    parent = ids["replacement_question_id"]
    child = ids["child_question_id"]
    added = client.post(
        "/questions",
        headers=admin_auth_headers,
        json={
            "project_id": project,
            "text": "Which observation explains it?",
            "question_type": "descriptive",
            "parent_question_ids": [child],
        },
    )
    assert added.status_code == 201, added.text
    grandchild = added.json()["data"]["question_id"]

    def questions(**filters):
        result = ask("lab_tracker_list_questions", project_id=project, **filters)
        return {row["question_id"] for row in result["data"]}

    assert questions(parent_question_id=parent) == {child}
    assert questions(ancestor_question_id=parent) == {child, grandchild}
    assert questions(ancestor_question_id=ids["root_question_id"]) == set()


def test_search_limits_hits_to_the_requested_kinds(client, admin_auth_headers, ask):
    project, east, _ = two_results(client, admin_auth_headers)
    note = client.post(
        "/notes",
        headers=admin_auth_headers,
        json={"project_id": project, "raw_content": "East trip"},
    )
    assert note.status_code == 201, note.text
    note_id = note.json()["data"]["note_id"]
    for include in ("notes", "questions", "questions,notes"):
        hits = ask("lab_tracker_search", project_id=project, query="East", include=include)["data"]
        assert [r["note_id"] for r in hits["notes"]] == ([note_id] if "notes" in include else [])
        assert [r["question_id"] for r in hits["questions"]] == (
            [east["question_id"]] if "questions" in include else []
        )


def test_session_types_and_statuses_select_different_records(client, admin_auth_headers, ask):
    ids = create_question_lineage(client, admin_auth_headers)
    project = ids["project_id"]
    sessions = {}
    for kind, fields in [
        ("operational", {}),
        ("scientific", {"primary_question_id": ids["child_question_id"]}),
    ]:
        response = client.post(
            "/sessions",
            headers=admin_auth_headers,
            json={"project_id": project, "session_type": kind, **fields},
        )
        assert response.status_code == 201, response.text
        sessions[kind] = response.json()["data"]["session_id"]

    def listed(**filters):
        result = ask("lab_tracker_list_sessions", project_id=project, **filters)
        return [r["session_id"] for r in result["data"]]

    assert listed(status="closed") == []
    for kind, session_id in sessions.items():
        assert listed(session_type=kind) == [session_id]
    closed = sessions["operational"]
    client.patch(
        f"/sessions/{closed}", headers=admin_auth_headers, json={"status": "closed"}
    ).raise_for_status()
    assert listed(status="closed") == [closed]
    assert listed(status="active") == [sessions["scientific"]]


def test_goal_types_and_statuses_select_different_records(client, admin_auth_headers, ask):
    project = create_project(client, admin_auth_headers)
    goals = {}
    for kind, status in [("paper", "planned"), ("talk", "abandoned")]:
        response = client.post(
            f"/projects/{project}/goals",
            headers=admin_auth_headers,
            json={"title": kind, "goal_type": kind, "status": status},
        )
        assert response.status_code == 201, response.text
        goals[kind] = response.json()["data"]["goal_id"]

    def listed(**filters):
        result = ask("lab_tracker_list_goals", project_id=project, **filters)
        return [r["goal_id"] for r in result["data"]]

    for kind, goal_id in goals.items():
        assert listed(goal_type=kind) == [goal_id]
    assert listed(status="abandoned") == [goals["talk"]]
    assert listed(status="planned") == [goals["paper"]]
    assert listed(status="accepted") == []


def test_staged_datasets_exclude_committed_results(client, admin_auth_headers, ask):
    project, east, west = two_results(client, admin_auth_headers)
    staged = client.post(
        "/datasets",
        headers=admin_auth_headers,
        json={"project_id": project, "primary_question_id": east["question_id"]},
    )
    assert staged.status_code == 201, staged.text

    def listed(status):
        result = ask("lab_tracker_list_datasets", project_id=project, status=status)
        return {row["dataset_id"] for row in result["data"]}

    assert listed("staged") == {staged.json()["data"]["dataset_id"]}
    assert listed("committed") == {east["dataset_id"], west["dataset_id"]}
    assert listed("archived") == set()


def _assert_ids(result, key, expected):
    assert result["meta"]["total"] == len(expected)
    assert len(result["data"]) == len(expected)
    assert {row[key] for row in result["data"]} == set(expected)


def test_project_status_selects_only_matching_projects(client, admin_auth_headers, ask):
    active = create_project(client, admin_auth_headers, "Current")
    _assert_ids(ask("lab_tracker_list_projects", status="archived"), "project_id", [])
    archived = create_record(
        client, admin_auth_headers, "/projects", name="Old", status="archived"
    )["project_id"]
    for status, expected in [("active", active), ("archived", archived)]:
        _assert_ids(ask("lab_tracker_list_projects", status=status), "project_id", [expected])


def test_question_search_distinguishes_questions_of_the_same_type(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Field sites")
    east = records.question("Is the east site open?")
    west = records.question("Is the west site open?")
    for term, expected in [
        ("east", [east]),
        ("west", [west]),
        ("site", [east, west]),
        ("north", []),
    ]:
        result = ask("lab_tracker_list_questions", project_id=records.project_id, search=term)
        _assert_ids(result, "question_id", expected)


@pytest.mark.parametrize(
    "collection,key",
    [
        ("questions", "question_id"),
        ("datasets", "dataset_id"),
        ("analyses", "analysis_id"),
        ("claims", "claim_id"),
    ],
)
def test_evidence_author_filters_keep_only_the_requested_work(
    client, admin_auth_headers, ask, collection, key
):
    project = create_project(client, admin_auth_headers)
    expected = {}
    for label in ("East", "West"):
        author = register_test_user(client, role=Role.ADMIN)

        result = create_result(client, author.headers, project, label)
        expected[author.user_id] = [result[key]]

    owner = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]
    expected[owner] = []
    for author_id, ids in expected.items():
        result = ask(f"lab_tracker_list_{collection}", project_id=project, created_by=author_id)
        _assert_ids(result, key, ids)


def test_goal_search_limits_shared_words_to_linked_notes_and_questions(
    client, admin_auth_headers, ask
):
    records = ProjectRecords(client, admin_auth_headers, "Field sites")
    goals = {}
    for site in ("East", "West"):
        question = records.question(f"Baseline at {site}?")
        note = records.create("/notes", raw_content=f"Baseline for {site}")["note_id"]
        goal = create_record(
            client,
            admin_auth_headers,
            "/goals",
            project_id=records.project_id,
            title=site,
            goal_type="paper",
            links=[
                {"entity_type": "question", "entity_id": question, "relation": "addresses"},
                {"entity_type": "note", "entity_id": note, "relation": "supporting_evidence"},
            ],
        )
        goals[goal["goal_id"]] = (question, note)

    def hits(**scope):
        result = ask("lab_tracker_search", query="Baseline", **scope)["data"]
        return (
            {row["question_id"] for row in result["questions"]},
            {row["note_id"] for row in result["notes"]},
        )

    assert hits(project_id=records.project_id) == (
        {q for q, n in goals.values()},
        {n for q, n in goals.values()},
    )
    for goal_id, (question, note) in goals.items():
        assert hits(goal_id=goal_id) == ({question}, {note})


def test_author_filter_limits_notes_in_one_shared_project(client, admin_auth_headers, ask):
    project = create_project(client, admin_auth_headers, "Shared")
    other = register_test_user(client)
    create_record(
        client,
        admin_auth_headers,
        f"/projects/{project}/members",
        user_id=other.user_id,
        role="contributor",
    )
    create_record(client, admin_auth_headers, "/notes", project_id=project, raw_content="First")
    selected = create_record(
        client, other.headers, "/notes", project_id=project, raw_content="Second"
    )
    response = ask("lab_tracker_list_notes", project_id=project, created_by=other.user_id)
    _assert_ids(response, "note_id", [selected["note_id"]])


def test_note_target_and_evidence_hash_must_both_match(client, admin_auth_headers, ask):
    project, east, west = two_results(client, admin_auth_headers)

    def note(side, checksum):
        return create_record(
            client,
            admin_auth_headers,
            "/notes",
            project_id=project,
            raw_content="Trial",
            targets=[{"entity_type": "dataset", "entity_id": side["dataset_id"]}],
            metadata={"evidence_content_hash": checksum},
        )["note_id"]

    selected = note(east, "hash-a")
    note(east, "hash-b")
    note(west, "hash-a")
    result = ask(
        "lab_tracker_list_notes",
        project_id=project,
        target_entity_type="dataset",
        target_entity_id=east["dataset_id"],
        evidence_content_hash="hash-a",
    )
    _assert_ids(result, "note_id", [selected])


def test_analysis_filters_require_both_the_question_and_the_dataset(
    client, admin_auth_headers, ask
):
    project, east, west = two_results(client, admin_auth_headers)
    for side, expected in [(east, [east["analysis_id"]]), (west, [])]:
        result = ask(
            "lab_tracker_list_analyses",
            project_id=project,
            question_id=side["question_id"],
            dataset_id=east["dataset_id"],
        )
        _assert_ids(result, "analysis_id", expected)
