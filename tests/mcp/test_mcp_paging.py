"""Walk each list to the end and compare the saved identities and link direction."""

from operator import itemgetter

import pytest

from lab_tracker.auth import Role
from tests.support.accounts import register_test_user
from tests.support.drafts import stage_note
from tests.support.drafts_patches import batch_patch
from tests.support.drafts_providers import FakeBatchDraftClient
from tests.support.project_graph import (
    ProjectRecords,
    create_project,
    create_record,
    create_result,
    two_results,
)

pytestmark = pytest.mark.feature_reads


def _assert_pages(ask, tool, identity, expected, **filters):
    def page(limit, offset):
        result = ask(tool, limit=limit, offset=offset, **filters)
        assert result["meta"]["total"] == len(expected)
        return [identity(row) for row in result["data"]]

    full = page(len(expected), 0)
    assert len(full) == len(expected)
    assert set(full) == expected
    for offset, entry in enumerate(full):
        assert page(1, offset) == [entry]
    assert page(1, len(expected)) == []


def test_projects(client, admin_auth_headers, ask):
    expected = {create_project(client, admin_auth_headers, site) for site in ("East", "West")}
    _assert_pages(ask, "lab_tracker_list_projects", itemgetter("project_id"), expected)


def test_notes_stay_in_the_selected_project(client, admin_auth_headers, ask):
    project = create_project(client, admin_auth_headers, "Visits")
    other = create_project(client, admin_auth_headers, "Unrelated")
    ids = {stage_note(client, admin_auth_headers, project, site) for site in ("East", "West")}
    stage_note(client, admin_auth_headers, other, "Unrelated")
    _assert_pages(ask, "lab_tracker_list_notes", itemgetter("note_id"), ids, project_id=project)


def test_personal_draft_queue_keeps_only_the_reviewers_assignments(client, admin_auth_headers, ask):
    def assign(headers, title):
        project = create_project(client, headers, title)
        stage_note(client, headers, project, title)
        client.app.state.graph_draft_client_factory = lambda settings: FakeBatchDraftClient(
            batch_patch(project)
        )
        batch = create_record(client, headers, "/batches/run-now", project_id=project)
        assert batch["status"] == "ready", batch
        return batch["change_set_id"]

    expected = {assign(admin_auth_headers, site) for site in ("East", "West")}
    other = register_test_user(client, role=Role.ADMIN)
    assign(other.headers, "Unrelated")
    _assert_pages(ask, "lab_tracker_list_my_drafts", itemgetter("change_set_id"), expected)


def test_history_includes_incoming_and_outgoing_replacements(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Revisions")
    original = records.question("Original?")

    def replace(source, text):
        refactor = create_record(
            client,
            admin_auth_headers,
            f"/questions/{source}/refactor",
            replacement={"text": text, "question_type": "descriptive", "status": "active"},
            reason="Clearer scope.",
        )
        return refactor["replacement_question"]["question_id"]

    middle = replace(original, "Revised?")
    latest = replace(middle, "Most recent?")
    _assert_pages(
        ask,
        "lab_tracker_list_question_refactors",
        itemgetter("source_question_id", "replacement_question_id"),
        {(original, middle), (middle, latest)},
        question_id=middle,
    )


def test_outgoing_claim_links_exclude_incoming_claims(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Claims")
    source, east, west, other = [
        records.create("/claims", statement=label, confidence=80)["claim_id"]
        for label in ("Conclusion", "East", "West", "Other")
    ]
    for start, end in [(source, east), (source, west), (other, source)]:
        create_record(
            client,
            admin_auth_headers,
            f"/claims/{start}/edges",
            target_claim_id=end,
            relation="extends",
        )
    _assert_pages(
        ask,
        "lab_tracker_list_claim_edges",
        itemgetter("claim_id", "target_claim_id"),
        {(source, east), (source, west)},
        claim_id=source,
    )


def test_goals_linked_to_one_question(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Plans")
    focus = records.question("Which site?")
    other = records.question("When?")

    def goal(title, question):
        return create_record(
            client,
            admin_auth_headers,
            "/goals",
            project_id=records.project_id,
            title=title,
            goal_type="paper",
            links=[{"entity_type": "question", "entity_id": question, "relation": "addresses"}],
        )["goal_id"]

    expected = {goal(site, focus) for site in ("East", "West")}
    goal("Time", other)
    _assert_pages(
        ask,
        "lab_tracker_list_node_goals",
        itemgetter("goal_id"),
        expected,
        project_id=records.project_id,
        entity_type="question",
        entity_id=focus,
    )


def test_paging_through_evidence_and_following_specific_links(client, admin_auth_headers, ask):
    project, east, west = two_results(client, admin_auth_headers)
    unrelated = create_project(client, admin_auth_headers, "Elsewhere")
    create_result(client, admin_auth_headers, unrelated, "North")
    for tool, key in [
        ("lab_tracker_list_questions", "question_id"),
        ("lab_tracker_list_datasets", "dataset_id"),
        ("lab_tracker_list_analyses", "analysis_id"),
        ("lab_tracker_list_claims", "claim_id"),
        ("lab_tracker_list_visualizations", "viz_id"),
    ]:
        _assert_pages(ask, tool, itemgetter(key), {east[key], west[key]}, project_id=project)

    for tool, key, link in [
        ("lab_tracker_list_analyses", "analysis_id", "dataset_id"),
        ("lab_tracker_list_analyses", "analysis_id", "question_id"),
        ("lab_tracker_list_claims", "claim_id", "analysis_id"),
        ("lab_tracker_list_claims", "claim_id", "dataset_id"),
        ("lab_tracker_list_visualizations", "viz_id", "claim_id"),
        ("lab_tracker_list_visualizations", "viz_id", "analysis_id"),
    ]:
        (linked,) = ask(tool, project_id=project, **{link: west[link]})["data"]
        assert linked[key] == west[key], (tool, link)


def test_paging_by_session_type_and_goal_type(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Meetings")
    question = records.question("Where?")
    records.create("/sessions", session_type="scientific", primary_question_id=question)
    records.create("/goals", goal_type="paper", title="Paper")
    sessions = {
        records.create("/sessions", session_type="operational")["session_id"] for _ in range(2)
    }
    goals = {
        records.create("/goals", goal_type="talk", title=title)["goal_id"]
        for title in ("East", "West")
    }
    _assert_pages(
        ask,
        "lab_tracker_list_sessions",
        itemgetter("session_id"),
        sessions,
        project_id=records.project_id,
        session_type="operational",
    )
    _assert_pages(
        ask,
        "lab_tracker_list_goals",
        itemgetter("goal_id"),
        goals,
        project_id=records.project_id,
        goal_type="talk",
    )
