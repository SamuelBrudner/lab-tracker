"""What reviewers see and what actually reaches the graph after commit."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from tests.support.drafts import create_project, project_note_question, upload_image_note
from tests.support.drafts_patches import draft_patch, link_note_update_draft
from tests.support.drafts_providers import FakeDraftClient
from tests.support.project_graph import two_results


def _data(response):
    assert response.is_success, response.text
    return response.json()["data"]


@pytest.fixture
def reviewer(client, admin_auth_headers):
    client.headers.update(admin_auth_headers)
    return client


def _propose(reviewer, note_id, patch):
    reviewer.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(patch)
    result = _data(reviewer.post(f"/notes/{note_id}/graph-drafts"))
    return "/graph-drafts/" + result["change_set_id"], result


def _accept(reviewer, path):
    return _data(reviewer.post(path + "/accept-all"))["operations"]


def _commit(reviewer, path):
    return reviewer.post(path + "/commit", json={"message": "Reviewed draft"})


def _creation(reviewer, project, kind, payload):
    patch = draft_patch(project)
    question = patch["operations"][0]
    patch["operations"] = [
        {
            **question,
            "entity_type": kind,
            "semantic_type": "create_entity",
            "payload_json": json.dumps(payload),
        }
    ]
    source = upload_image_note(reviewer, reviewer.headers, project)
    path, draft = _propose(reviewer, source, patch)
    assert draft["status"] == "ready", draft
    (approved,) = _accept(reviewer, path)
    assert approved["payload"] == payload
    return path


def _created_record(reviewer, project, kind, route, **payload):
    path = _creation(reviewer, project, kind, payload)
    (operation,) = _data(_commit(reviewer, path))["operations"]
    return _data(reviewer.get(f"/{route}/{operation['result_entity_id']}"))


def test_a_reviewed_session_keeps_its_historical_start(reviewer):
    project = create_project(reviewer, reviewer.headers)
    session = _created_record(
        reviewer,
        project,
        "session",
        "sessions",
        project_id=project,
        session_type="operational",
        started_at="2024-01-01T12:45:00Z",
    )
    assert datetime.fromisoformat(session["started_at"].replace("Z", "+00:00")) == datetime(
        2024, 1, 1, 12, 45, tzinfo=timezone.utc
    )


def test_reviewed_questions_keep_their_roles_on_datasets_and_claims(reviewer):
    project, east, west = two_results(reviewer, reviewer.headers)
    questions = [east["question_id"], west["question_id"]]
    primary = _data(
        reviewer.post(
            "/questions",
            json={
                "project_id": project,
                "text": "What changed?",
                "question_type": "descriptive",
                "status": "active",
            },
        )
    )["question_id"]
    sample = {"path": "raw/sample.csv", "checksum": "abc", "size_bytes": 124}
    dataset = _created_record(
        reviewer,
        project,
        "dataset",
        "datasets",
        project_id=project,
        primary_question_id=primary,
        secondary_question_ids=questions,
        commit_manifest={"files": [sample]},
    )
    (saved_file,) = dataset["commit_manifest"]["files"]
    assert {key: saved_file[key] for key in sample} == sample
    assert sorted((q["question_id"], q["role"]) for q in dataset["question_links"]) == sorted(
        [(primary, "primary"), *((key, "secondary") for key in questions)]
    )
    citation = {
        "source_system": "s3",
        "uri": "s3://archive/previous.csv",
        "content_hash": "sha256:prior",
    }
    claim = _created_record(
        reviewer,
        project,
        "claim",
        "claims",
        project_id=project,
        statement="Both changed",
        confidence=75,
        answers_question_ids=questions,
        verification_plan="Repeat both measurements",
        external_citations=[citation],
    )
    assert claim["verification_plan"] == "Repeat both measurements"
    (source,) = claim["external_citations"]
    assert {key: source[key] for key in citation} == citation
    assert sorted(claim["answers_question_ids"]) == sorted(questions)


def test_approved_analysis_and_figure_keep_both_sources(reviewer):
    project, east, west = two_results(reviewer, reviewer.headers)
    artifact = {
        "source_system": "s3",
        "uri": "s3://archive/input.csv",
        "content_hash": "sha256:input",
    }
    datasets = [east["dataset_id"], west["dataset_id"]]
    analysis = _created_record(
        reviewer,
        project,
        "analysis",
        "analyses",
        project_id=project,
        dataset_ids=datasets,
        method_hash="model",
        code_version="v1",
        environment_hash="env-1",
        external_artifacts=[artifact],
    )
    assert analysis["environment_hash"] == "env-1"
    (saved,) = analysis["external_artifacts"]
    assert {key: saved[key] for key in artifact} == artifact
    assert sorted(analysis["dataset_ids"]) == sorted(datasets)
    claims = [east["claim_id"], west["claim_id"]]
    figure = _created_record(
        reviewer,
        project,
        "visualization",
        "visualizations",
        analysis_id=east["analysis_id"],
        viz_type="scatter",
        file_path="pair.png",
        caption="A comparison of both runs",
        related_claim_ids=claims,
    )
    assert figure["caption"] == "A comparison of both runs"
    assert sorted(figure["related_claim_ids"]) == sorted(claims)


def test_a_comment_keeps_the_original_approval(reviewer):
    project = create_project(reviewer, reviewer.headers)
    path = _creation(
        reviewer, project, "note", {"project_id": project, "raw_content": "Review result."}
    )
    (before,) = _data(reviewer.get(path))["operations"]
    assert before["acceptance_mode"] == "bulk_accepted"
    _data(
        reviewer.patch(
            path + "/operations/" + before["operation_id"], json={"review_note": "Discuss later"}
        )
    )
    (after,) = _data(reviewer.get(path))["operations"]
    assert after["review_note"] == "Discuss later"
    for key in ("acceptance_mode", "accepted_at", "accepted_by"):
        assert after[key] == before[key]


def test_ambiguous_question_reference_stops_review(reviewer):
    project = create_project(reviewer, reviewer.headers)
    source = upload_image_note(reviewer, reviewer.headers, project)
    patch = draft_patch(project)
    question, note = patch["operations"]
    payload = {**json.loads(question["payload_json"]), "text": "What color was it?"}
    other = {**question, "payload_json": json.dumps(payload)}
    patch["operations"] = [question, other, note]
    _, failed = _propose(reviewer, source, patch)
    assert failed["status"] == "failed"
    assert _data(reviewer.get("/questions", params={"project_id": project})) == []


def test_a_draft_cannot_claim_a_direct_session_retry_id(reviewer):
    project = create_project(reviewer, reviewer.headers)
    source = upload_image_note(reviewer, reviewer.headers, project)
    patch = draft_patch(project)
    payload = {"project_id": project, "session_type": "operational", "client_capture_id": "start"}
    patch["operations"] = [
        {
            **patch["operations"][0],
            "entity_type": "session",
            "semantic_type": "create_entity",
            "payload_json": json.dumps(payload),
        }
    ]
    _, draft = _propose(reviewer, source, patch)
    assert draft["status"] == "failed"
    assert _data(reviewer.get("/sessions", params={"project_id": project})) == []
    assert reviewer.post("/sessions", json=payload).status_code == 201


@pytest.mark.parametrize("kind", ["project", "question", "note"])
def test_replaying_a_reviewed_capture_does_not_create_a_second_record(reviewer, kind):
    project = create_project(reviewer, reviewer.headers)
    payload = {
        "question": {"project_id": project, "text": "How many?", "question_type": "descriptive"},
        "note": {
            "project_id": project,
            "raw_content": "Ten items.",
            "transcribed_text": "Ten in the first batch.",
        },
        "project": {"name": "Follow-up work"},
    }[kind]
    payload["client_capture_id"] = "capture-1"
    path = _creation(reviewer, project, kind, payload)
    saved = _data(_commit(reviewer, path))["operations"][0]["result_entity_id"]
    url = "/" + kind + "s"
    params = {} if kind == "project" else {"project_id": project}
    key = kind + "_id"
    before = _data(reviewer.get(url, params=params))
    assert saved in {row[key] for row in before}
    replay = reviewer.post(url, json=payload)
    # Replaying as a direct write may conflict with the original draft attribution.
    if replay.status_code == 409:
        assert replay.json()["error"]["code"] == "conflict"
    else:
        assert _data(replay)[key] == saved
    after = _data(reviewer.get(url, params=params))
    assert sorted(row[key] for row in after) == sorted(row[key] for row in before)
    record = _data(reviewer.get(f"{url}/{saved}"))
    assert record["client_capture_id"] == "capture-1"
    if kind == "note":
        assert record["raw_content"] == "Ten items."
        assert record["transcribed_text"] == "Ten in the first batch."


def test_approved_goal_keeps_its_deadline_and_question_slot(reviewer):
    project, _, question = project_note_question(reviewer, reviewer.headers)
    goal = _created_record(
        reviewer,
        project,
        "goal",
        "goals",
        project_id=project,
        goal_type="paper",
        title="Findings",
        target_date="2030-02-01",
        links=[
            {
                "entity_type": "question",
                "entity_id": question,
                "relation": "addresses",
                "slot": "Discussion",
            }
        ],
    )
    assert goal["target_date"] == "2030-02-01"
    (link,) = goal["links"]
    assert link["target"] == {"entity_type": "question", "entity_id": question}
    assert link["slot"] == "Discussion"


def _propose_goal(reviewer, project, source, semantic_type, payload, goal_id=None):
    patch = draft_patch(project)
    patch["operations"] = [
        {
            **patch["operations"][0],
            "op": "update" if goal_id else "create",
            "entity_type": "goal",
            "semantic_type": semantic_type,
            "target_entity_id": goal_id,
            "payload_json": json.dumps(payload),
        }
    ]
    return _propose(reviewer, source, patch)


def test_reviewed_goal_link_is_committed_to_the_selected_question(reviewer):
    project, source, question = project_note_question(reviewer, reviewer.headers)
    goal = _data(
        reviewer.post(f"/projects/{project}/goals", json={"goal_type": "paper", "title": "Paper"})
    )
    goal_id = goal["goal_id"]
    target = {"entity_type": "question", "entity_id": question}
    path, draft = _propose_goal(
        reviewer,
        project,
        source,
        "link_node_to_goal",
        {"links": [{**target, "relation": "addresses"}]},
        goal_id,
    )
    assert draft["status"] == "ready", draft
    _accept(reviewer, path)
    assert _data(reviewer.get(f"/goals/{goal_id}"))["links"] == []
    _data(_commit(reviewer, path))
    (link,) = _data(reviewer.get(f"/goals/{goal_id}"))["links"]
    assert link["target"] == target
    assert link["relation"] == "addresses"
    assert link["link_status"] == "committed"


def test_invalid_paper_attributes_cannot_create_a_goal(reviewer):
    project = create_project(reviewer, reviewer.headers)
    source = upload_image_note(reviewer, reviewer.headers, project)
    _, draft = _propose_goal(
        reviewer,
        project,
        source,
        "suggest_new_goal",
        {
            "project_id": project,
            "goal_type": "paper",
            "title": "Paper",
            "attributes": {"typo": "x"},
        },
    )
    assert draft["status"] == "failed", draft
    assert _data(reviewer.get(f"/projects/{project}/goals")) == []


@pytest.mark.parametrize(
    "edit, valid",
    [
        ({"attributes": {"typo_field": "blocked"}}, False),
        ({"goal_type": "grant"}, False),
        ({"goal_type": "grant", "attributes": {"funding_agency": "NIH"}}, True),
    ],
)
def test_reviewed_goal_type_and_attributes_change_together(reviewer, edit, valid):
    project = create_project(reviewer, reviewer.headers)
    source = upload_image_note(reviewer, reviewer.headers, project)
    original = {"goal_type": "paper", "attributes": {"target_venue": "Cell"}}
    goal = _data(reviewer.post(f"/projects/{project}/goals", json={"title": "Pilot", **original}))
    goal_id = goal["goal_id"]
    path, draft = _propose_goal(reviewer, project, source, "update_goal", edit, goal_id)
    if valid:
        assert draft["status"] == "ready", draft
        _accept(reviewer, path)
        _data(_commit(reviewer, path))
    else:
        assert draft["status"] == "failed", draft
    saved = _data(reviewer.get(f"/goals/{goal_id}"))
    assert {key: saved[key] for key in original} == (edit if valid else original)


def test_project_is_created_in_the_approved_group(reviewer):
    project = create_project(reviewer, reviewer.headers)
    group = _data(reviewer.post("/groups", json={"name": "Review team"}))["group_id"]
    path = _creation(reviewer, project, "project", {"group_id": group, "name": "Team project"})
    saved = _data(_commit(reviewer, path))["operations"][0]["result_entity_id"]
    assert _data(reviewer.get("/projects/" + saved))["group_id"] == group


@pytest.mark.parametrize("kind", ["question", "claim"])
def test_manual_edits_are_distinct_from_the_reviewed_revision(reviewer, kind):
    project = create_project(reviewer, reviewer.headers)
    field = "text" if kind == "question" else "statement"
    payload = {"project_id": project, field: "First version"}
    if kind == "question":
        payload["question_type"] = "descriptive"
    else:
        payload["confidence"] = 50
    path = _creation(reviewer, project, kind, payload)
    draft = _data(_commit(reviewer, path))
    saved = draft["operations"][0]["result_entity_id"]
    url = f"/{kind}s/{saved}"
    _data(reviewer.patch(url, json={field: "Correction"}))
    original, edited = _data(reviewer.get(url + "/versions"))
    assert original["change_set_id"] == draft["change_set_id"]
    assert original["committed_at"] == draft["committed_at"]
    assert edited["snapshot"][field] == "Correction"
    assert edited["change_set_id"] is None
    assert edited["committed_at"] is None


def test_conflicting_link_edits_cannot_overwrite_each_other(reviewer):
    project, source, first = project_note_question(reviewer, reviewer.headers)
    second = _data(
        reviewer.post(
            "/questions",
            json={"project_id": project, "text": "What color?", "question_type": "descriptive"},
        )
    )["question_id"]
    patch = link_note_update_draft(source, first)
    other = link_note_update_draft(source, second)["operations"][0]
    patch["operations"].append({**other, "client_ref": "other"})
    path, draft = _propose(reviewer, source, patch)
    assert draft["status"] == "ready"
    assert reviewer.post(path + "/accept-all").status_code == 422
    operations = _data(reviewer.get(path))["operations"]
    assert [op["status"] for op in operations] == ["proposed", "proposed"]
    for op in operations:
        _data(
            reviewer.patch(path + "/operations/" + op["operation_id"], json={"status": "accepted"})
        )
    assert _commit(reviewer, path).status_code == 422
    assert _data(reviewer.get("/notes/" + source))["targets"] == []

    combined = [{"entity_type": "question", "entity_id": q} for q in (first, second)]
    for op in operations:
        _data(
            reviewer.patch(
                path + "/operations/" + op["operation_id"],
                json={"payload": {"targets": combined}, "status": "accepted"},
            )
        )
    assert _data(_commit(reviewer, path))["status"] == "committed"
    saved = _data(reviewer.get("/notes/" + source))
    assert {target["entity_id"] for target in saved["targets"]} == {first, second}


def test_committing_a_link_preserves_intervening_edits(reviewer):
    project, source, first = project_note_question(reviewer, reviewer.headers)
    path, draft = _propose(reviewer, source, link_note_update_draft(source, first))
    assert draft["triage"]["groups"][0]["lane"] == "confirmations"
    _accept(reviewer, path)
    session = _data(
        reviewer.post("/sessions", json={"project_id": project, "session_type": "operational"})
    )
    added = [{"entity_type": "session", "entity_id": session["session_id"]}]
    url = "/notes/" + source
    _data(reviewer.patch(url, json={"targets": added}))
    assert _commit(reviewer, path).status_code == 422
    assert _data(reviewer.get(url))["targets"] == added
    assert _data(reviewer.get(path))["status"] == "ready"
