from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    EntityOrigin,
    EntityRef,
    EntityType,
    GraphChangeSet,
    GraphChangeSetStatus,
    QuestionStatus,
    QuestionType,
)
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


@pytest.mark.parametrize(
    ("source_status", "replacement_status"),
    [
        (QuestionStatus.STAGED, QuestionStatus.STAGED),
        (QuestionStatus.ACTIVE, QuestionStatus.STAGED),
        (QuestionStatus.ACTIVE, QuestionStatus.ACTIVE),
    ],
)
def test_question_refactor_supports_staged_and_active_replacements(
    source_status: QuestionStatus,
    replacement_status: QuestionStatus,
):
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Question Refactor", actor=actor)
    source = api.create_question(
        project_id=project.project_id,
        text="How should the broad question be framed?",
        question_type=QuestionType.DESCRIPTIVE,
        status=source_status,
        actor=actor,
    )

    result = api.refactor_question(
        source.question_id,
        replacement_text="Which experimental contrast is testable this week?",
        replacement_question_type=QuestionType.HYPOTHESIS_DRIVEN,
        replacement_status=replacement_status,
        reason="Make the question testable before project launch.",
        actor=actor,
    )

    assert result.source_question.status == QuestionStatus.SUPERSEDED
    assert (
        result.source_question.superseded_by_question_id == result.replacement_question.question_id
    )
    assert result.replacement_question.status == replacement_status
    assert result.replacement_question.supersedes_question_id == source.question_id
    assert result.refactor.source_snapshot["status"] == source_status.value
    assert result.refactor.replacement_snapshot["status"] == replacement_status.value
    assert (
        api.list_question_refactors(source.question_id)[0].refactor_id
        == result.refactor.refactor_id
    )
    assert (
        api.list_question_refactors(result.replacement_question.question_id)[0].refactor_id
        == result.refactor.refactor_id
    )


def test_question_refactor_moves_only_selected_children_and_notes():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Question Refactor Moves", actor=actor)
    parent = api.create_question(
        project_id=project.project_id,
        text="What is the project frame?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    source = api.create_question(
        project_id=project.project_id,
        text="Does the original leaf question make sense?",
        question_type=QuestionType.HYPOTHESIS_DRIVEN,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[parent.question_id],
        actor=actor,
    )
    moved_child = api.create_question(
        project_id=project.project_id,
        text="Which child should move?",
        question_type=QuestionType.METHOD_DEV,
        parent_question_ids=[source.question_id],
        actor=actor,
    )
    retained_child = api.create_question(
        project_id=project.project_id,
        text="Which child remains historical?",
        question_type=QuestionType.METHOD_DEV,
        parent_question_ids=[source.question_id],
        actor=actor,
    )
    moved_note = api.create_note(
        project_id=project.project_id,
        raw_content="Move this note to the refined question.",
        targets=[EntityRef(entity_type=EntityType.QUESTION, entity_id=source.question_id)],
        actor=actor,
    )
    retained_note = api.create_note(
        project_id=project.project_id,
        raw_content="Keep this note on the historical wording.",
        targets=[EntityRef(entity_type=EntityType.QUESTION, entity_id=source.question_id)],
        actor=actor,
    )

    result = api.refactor_question(
        source.question_id,
        replacement_text="Does the refined leaf question support a direct assay?",
        replacement_question_type=QuestionType.HYPOTHESIS_DRIVEN,
        replacement_status=QuestionStatus.ACTIVE,
        reason="Separate current testable framing from historical wording.",
        child_question_ids_to_reparent=[moved_child.question_id],
        note_ids_to_retarget=[moved_note.note_id],
        actor=actor,
    )

    replacement_id = result.replacement_question.question_id
    assert result.replacement_question.parent_question_ids == [parent.question_id]
    assert api.get_question(source.question_id).superseded_by_question_id == replacement_id
    assert api.get_question(moved_child.question_id).parent_question_ids == [replacement_id]
    assert api.get_question(retained_child.question_id).parent_question_ids == [source.question_id]
    assert api.get_note(moved_note.note_id).targets == [
        EntityRef(entity_type=EntityType.QUESTION, entity_id=replacement_id)
    ]
    assert api.get_note(retained_note.note_id).targets == [
        EntityRef(entity_type=EntityType.QUESTION, entity_id=source.question_id)
    ]
    assert result.refactor.relationship_changes == {
        "child_question_ids_reparented": [str(moved_child.question_id)],
        "note_ids_retargeted": [str(moved_note.note_id)],
        "dataset_session_analysis_claim_links_moved": False,
    }


def test_question_refactor_validates_source_status_relationships_and_cycles():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Question Refactor Validation", actor=actor)
    other_project = api.create_project("Other Refactor Validation", actor=actor)
    source = api.create_question(
        project_id=project.project_id,
        text="Should this question be refactored?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    child = api.create_question(
        project_id=project.project_id,
        text="Direct child",
        question_type=QuestionType.METHOD_DEV,
        parent_question_ids=[source.question_id],
        actor=actor,
    )
    grandchild = api.create_question(
        project_id=project.project_id,
        text="Grandchild",
        question_type=QuestionType.METHOD_DEV,
        parent_question_ids=[child.question_id],
        actor=actor,
    )
    other_question = api.create_question(
        project_id=other_project.project_id,
        text="Other project question",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    other_note = api.create_note(
        project_id=other_project.project_id,
        raw_content="Other project note",
        actor=actor,
    )

    with pytest.raises(ValidationError, match="reason"):
        api.refactor_question(
            source.question_id,
            replacement_text="Missing reason replacement",
            replacement_question_type=QuestionType.DESCRIPTIVE,
            replacement_status=QuestionStatus.STAGED,
            reason=" ",
            actor=actor,
        )
    with pytest.raises(ValidationError, match="source as a parent"):
        api.refactor_question(
            source.question_id,
            replacement_text="Source parent replacement",
            replacement_question_type=QuestionType.DESCRIPTIVE,
            replacement_status=QuestionStatus.STAGED,
            reason="Reject source-as-parent.",
            replacement_parent_question_ids=[source.question_id],
            actor=actor,
        )
    with pytest.raises(ValidationError, match="same project"):
        api.refactor_question(
            source.question_id,
            replacement_text="Cross-project parent replacement",
            replacement_question_type=QuestionType.DESCRIPTIVE,
            replacement_status=QuestionStatus.STAGED,
            reason="Reject cross-project parent.",
            replacement_parent_question_ids=[other_question.question_id],
            actor=actor,
        )
    with pytest.raises(ValidationError, match="same project"):
        api.refactor_question(
            source.question_id,
            replacement_text="Cross-project child replacement",
            replacement_question_type=QuestionType.DESCRIPTIVE,
            replacement_status=QuestionStatus.STAGED,
            reason="Reject cross-project child move.",
            child_question_ids_to_reparent=[other_question.question_id],
            actor=actor,
        )
    with pytest.raises(ValidationError, match="same project"):
        api.refactor_question(
            source.question_id,
            replacement_text="Cross-project note replacement",
            replacement_question_type=QuestionType.DESCRIPTIVE,
            replacement_status=QuestionStatus.STAGED,
            reason="Reject cross-project note move.",
            note_ids_to_retarget=[other_note.note_id],
            actor=actor,
        )
    with pytest.raises(ValidationError, match="acyclic"):
        api.refactor_question(
            source.question_id,
            replacement_text="Cyclic replacement",
            replacement_question_type=QuestionType.DESCRIPTIVE,
            replacement_status=QuestionStatus.STAGED,
            reason="Reject cyclic child move.",
            replacement_parent_question_ids=[grandchild.question_id],
            child_question_ids_to_reparent=[child.question_id],
            actor=actor,
        )

    answered = api.create_question(
        project_id=project.project_id,
        text="Answered question",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    api.update_question(answered.question_id, status=QuestionStatus.ANSWERED, actor=actor)
    abandoned = api.create_question(
        project_id=project.project_id,
        text="Abandoned question",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    api.update_question(
        abandoned.question_id,
        status=QuestionStatus.ABANDONED,
        terminal_reason="Question was ruled out before refactor.",
        actor=actor,
    )
    for invalid_source in (answered, abandoned):
        with pytest.raises(ValidationError, match="staged or active"):
            api.refactor_question(
                invalid_source.question_id,
                replacement_text="Invalid source replacement",
                replacement_question_type=QuestionType.DESCRIPTIVE,
                replacement_status=QuestionStatus.STAGED,
                reason="Reject terminal source.",
                actor=actor,
            )


def test_question_refactor_records_entity_versions_for_every_changed_question():
    """L109: refactors must appear in /questions/{id}/versions like other edits."""

    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Question Refactor Versions", actor=actor)
    source = api.create_question(
        project_id=project.project_id,
        text="Does the original wording hold?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    moved_child = api.create_question(
        project_id=project.project_id,
        text="Which child moves?",
        question_type=QuestionType.METHOD_DEV,
        parent_question_ids=[source.question_id],
        actor=actor,
    )
    retained_child = api.create_question(
        project_id=project.project_id,
        text="Which child stays?",
        question_type=QuestionType.METHOD_DEV,
        parent_question_ids=[source.question_id],
        actor=actor,
    )

    result = api.refactor_question(
        source.question_id,
        replacement_text="Does the refined wording hold?",
        replacement_question_type=QuestionType.DESCRIPTIVE,
        replacement_status=QuestionStatus.ACTIVE,
        reason="Sharpen the wording.",
        child_question_ids_to_reparent=[moved_child.question_id],
        actor=actor,
    )

    def versions(question_id):
        return api.list_entity_versions(entity_type=EntityType.QUESTION, entity_id=question_id)

    replacement_id = result.replacement_question.question_id
    source_versions = versions(source.question_id)
    assert [item.version_number for item in source_versions] == [1, 2]
    assert source_versions[-1].snapshot == api.get_question(source.question_id).model_dump(
        mode="json"
    )
    assert source_versions[-1].snapshot["status"] == QuestionStatus.SUPERSEDED.value
    replacement_versions = versions(replacement_id)
    assert [item.version_number for item in replacement_versions] == [1]
    assert replacement_versions[0].snapshot == api.get_question(replacement_id).model_dump(
        mode="json"
    )
    moved_versions = versions(moved_child.question_id)
    assert [item.version_number for item in moved_versions] == [1, 2]
    assert moved_versions[-1].snapshot["parent_question_ids"] == [str(replacement_id)]
    assert [item.version_number for item in versions(retained_child.question_id)] == [1]


def test_question_refactor_stamps_origin_on_replacement():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Question Refactor Origin", actor=actor)
    source = api.create_question(
        project_id=project.project_id,
        text="How should the broad question be framed?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    source_note = api.create_note(
        project_id=project.project_id, raw_content="Merged capture", actor=actor
    )
    change_set = GraphChangeSet(
        change_set_id=uuid4(),
        project_id=project.project_id,
        source_note_id=source_note.note_id,
        model="fake-gpt",
        prompt_version="multimodal-graph-draft-v4",
        status=GraphChangeSetStatus.COMMITTING,
    )
    api.graph_drafts.records.save_graph_change_set(change_set)
    change_set_id = change_set.change_set_id

    result = api.refactor_question(
        source.question_id,
        replacement_text="Which experimental contrast is testable this week?",
        replacement_question_type=QuestionType.HYPOTHESIS_DRIVEN,
        replacement_status=QuestionStatus.ACTIVE,
        reason="Merged by a reviewed graph draft.",
        actor=actor,
        origin=EntityOrigin.AI_SUGGESTED,
        change_set_id=change_set_id,
        origin_provider="openai",
        origin_model="fake-gpt",
        origin_prompt_version="multimodal-graph-draft-v4",
    )

    replacement = api.get_question(result.replacement_question.question_id)
    assert replacement.origin == EntityOrigin.AI_SUGGESTED
    assert replacement.change_set_id == change_set_id
    assert replacement.origin_provider == "openai"
    assert replacement.origin_model == "fake-gpt"
    assert replacement.origin_prompt_version == "multimodal-graph-draft-v4"
    assert result.refactor.replacement_snapshot["origin"] == "ai_suggested"
    superseded = api.get_question(source.question_id)
    assert superseded.status == QuestionStatus.SUPERSEDED
    assert superseded.origin == EntityOrigin.USER
    assert superseded.change_set_id is None
    # The default path is unchanged: a direct human refactor stays user-origin.
    human = api.create_question(
        project_id=project.project_id,
        text="A second question to refactor by hand.",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    human_result = api.refactor_question(
        human.question_id,
        replacement_text="A hand-refactored replacement.",
        replacement_question_type=QuestionType.DESCRIPTIVE,
        replacement_status=QuestionStatus.STAGED,
        reason="Manual cleanup.",
        actor=actor,
    )
    assert human_result.replacement_question.origin == EntityOrigin.USER


def test_question_refactor_routes_persist_supersession_and_relationship_moves(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Question refactor routes"},
        headers=headers,
    ).json()["data"]["project_id"]
    source_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does this broad question need refactoring?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    child_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which child should follow the refined question?",
            "question_type": "method_dev",
            "parent_question_ids": [source_id],
        },
        headers=headers,
    ).json()["data"]["question_id"]
    note_id = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Move this interpretation to the refined question.",
            "targets": [{"entity_type": "question", "entity_id": source_id}],
        },
        headers=headers,
    ).json()["data"]["note_id"]

    missing_reason = client.post(
        f"/questions/{source_id}/refactor",
        json={
            "replacement": {
                "text": "Missing reason replacement",
                "question_type": "descriptive",
                "status": "staged",
            },
        },
        headers=headers,
    )
    assert missing_reason.status_code == 422

    response = client.post(
        f"/questions/{source_id}/refactor",
        json={
            "replacement": {
                "text": "Which concrete comparison should this project test?",
                "question_type": "hypothesis_driven",
                "status": "active",
            },
            "reason": "Make the project question testable before work begins.",
            "child_question_ids_to_reparent": [child_id],
            "note_ids_to_retarget": [note_id],
        },
        headers=headers,
    )

    assert response.status_code == 201
    payload = response.json()["data"]
    replacement_id = payload["replacement_question"]["question_id"]
    assert payload["source_question"]["status"] == "superseded"
    assert payload["source_question"]["superseded_by_question_id"] == replacement_id
    assert payload["replacement_question"]["supersedes_question_id"] == source_id
    assert payload["refactor"]["source_question_id"] == source_id
    assert payload["refactor"]["replacement_question_id"] == replacement_id
    assert payload["refactor"]["relationship_changes"] == {
        "child_question_ids_reparented": [child_id],
        "note_ids_retargeted": [note_id],
        "dataset_session_analysis_claim_links_moved": False,
    }

    child = client.get(f"/questions/{child_id}", headers=headers)
    assert child.status_code == 200
    assert child.json()["data"]["parent_question_ids"] == [replacement_id]
    note = client.get(f"/notes/{note_id}", headers=headers)
    assert note.status_code == 200
    assert note.json()["data"]["targets"] == [
        {"entity_type": "question", "entity_id": replacement_id}
    ]
    source_history = client.get(f"/questions/{source_id}/refactors", headers=headers)
    replacement_history = client.get(f"/questions/{replacement_id}/refactors", headers=headers)
    assert source_history.status_code == 200
    assert replacement_history.status_code == 200
    assert source_history.json()["data"][0]["refactor_id"] == payload["refactor"]["refactor_id"]
    assert (
        replacement_history.json()["data"][0]["refactor_id"] == payload["refactor"]["refactor_id"]
    )


def test_question_refactor_history_pages_include_both_replacements(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project = client.post(
        "/projects",
        json={"name": "Question refactor paging"},
        headers=headers,
    )
    assert project.status_code == 201, project.text
    source = client.post(
        "/questions",
        json={
            "project_id": project.json()["data"]["project_id"],
            "text": "Which question starts the refactor chain?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    )
    assert source.status_code == 201, source.text
    chain = [source.json()["data"]["question_id"]]
    refactor_ids = []
    for step in range(2):
        refactor = client.post(
            f"/questions/{chain[-1]}/refactor",
            json={
                "replacement": {
                    "text": f"Refined question step {step}",
                    "question_type": "descriptive",
                    "status": "active",
                },
                "reason": f"Refactor step {step}.",
            },
            headers=headers,
        )
        assert refactor.status_code == 201, refactor.text
        saved = refactor.json()["data"]
        refactor_ids.append(saved["refactor"]["refactor_id"])
        chain.append(saved["replacement_question"]["question_id"])

    for offset in range(3):
        page = client.get(
            f"/questions/{chain[1]}/refactors",
            params={"limit": 1, "offset": offset},
            headers=headers,
        )
        assert page.status_code == 200, page.text
        assert page.json()["meta"]["total"] == 2
        entries = page.json()["data"]
        assert [row["refactor_id"] for row in entries] == refactor_ids[offset : offset + 1]
        for entry in entries:
            assert entry["source_question_id"] == chain[offset]
            linked = client.get(f"/questions/{entry['replacement_question_id']}", headers=headers)
            assert linked.status_code == 200, linked.text
            question = linked.json()["data"]
            assert question["question_id"] == chain[offset + 1]
            assert question["text"] == f"Refined question step {offset}"
            assert question["supersedes_question_id"] == entry["source_question_id"]
