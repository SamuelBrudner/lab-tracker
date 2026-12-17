from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.auth import AuthContext, Role
from lab_tracker.errors import NotFoundError
from lab_tracker.models import (
    ClaimStatus,
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeOperationStatus,
    GraphChangeSet,
    GraphChangeSetStatus,
    QuestionStatus,
    QuestionType,
)
from lab_tracker.sqlalchemy_repository_parts import versions as version_store
from tests.support.api import repository_backed_api


def _actor(role: Role = Role.ADMIN) -> AuthContext:
    return AuthContext(user_id=uuid4(), role=role)


def test_writes_and_diffs_only_load_the_versions_they_need(monkeypatch):
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Bounded history", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Initial?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    loaded = []
    convert = version_store.entity_version_from_model

    def track(row):
        loaded.append(row.version_number)
        return convert(row)

    monkeypatch.setattr(version_store, "entity_version_from_model", track)
    for number in range(1, 11):
        api.update_question(question.question_id, text=f"Revision {number}?", actor=actor)
    assert len(loaded) <= 10
    loaded.clear()
    api.update_question(question.question_id, text="Revision 10?", actor=actor)
    assert not loaded
    key = {"entity_type": EntityType.QUESTION, "entity_id": question.question_id}
    diff = api.diff_entity_versions(**key, from_version=8, to_version=3)
    assert diff.changed_fields["text"] == {"before": "Revision 7?", "after": "Revision 2?"}
    assert sorted(loaded) == [3, 8]
    assert not api.diff_entity_versions(**key, from_version=7, to_version=7).changed_fields
    with pytest.raises(NotFoundError):
        api.diff_entity_versions(**key, from_version=1, to_version=12)


def test_timestamp_only_change_does_not_add_a_version():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("History", actor=actor)
    claim = api.create_claim(
        project_id=project.project_id, statement="Same", confidence=40, actor=actor
    )
    key = {"entity_type": EntityType.CLAIM, "entity_id": claim.claim_id}
    original = api.list_entity_versions(**key)[0]
    api.update_claim(claim.claim_id, statement=claim.statement, actor=actor)
    claim.updated_at += timedelta(seconds=1)
    saved = api.entity_versions.record_entity_version(
        api.claims.repository, entity=claim, actor=actor, **key
    )
    assert saved == original
    assert api.list_entity_versions(**key) == [original]


def test_question_versions_capture_prior_snapshot_and_diff():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Versioned questions", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="What is the baseline?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )

    api.update_question(
        question.question_id,
        text="What is the evoked baseline?",
        hypothesis="Stimulus changes baseline activity.",
        actor=actor,
    )

    versions = api.list_entity_versions(
        entity_type=EntityType.QUESTION,
        entity_id=question.question_id,
    )
    assert [version.version_number for version in versions] == [1, 2]
    assert versions[0].snapshot["text"] == "What is the baseline?"
    assert versions[1].snapshot["text"] == "What is the evoked baseline?"

    diff = api.diff_entity_versions(
        entity_type=EntityType.QUESTION,
        entity_id=question.question_id,
        from_version=1,
        to_version=2,
    )
    assert diff.changed_fields["text"] == {
        "before": "What is the baseline?",
        "after": "What is the evoked baseline?",
    }
    assert diff.changed_fields["hypothesis"] == {
        "before": None,
        "after": "Stimulus changes baseline activity.",
    }


def test_claim_versions_capture_prior_snapshot_and_diff():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Versioned claims", actor=actor)
    claim = api.create_claim(
        project_id=project.project_id,
        statement="The phenotype is stable.",
        confidence=40,
        status=ClaimStatus.PROPOSED,
        actor=actor,
    )

    api.update_claim(
        claim.claim_id,
        statement="The phenotype is state dependent.",
        confidence=65,
        actor=actor,
    )

    versions = api.list_entity_versions(
        entity_type=EntityType.CLAIM,
        entity_id=claim.claim_id,
    )
    assert [version.version_number for version in versions] == [1, 2]
    assert versions[0].snapshot["statement"] == "The phenotype is stable."
    assert versions[1].snapshot["statement"] == "The phenotype is state dependent."

    diff = api.diff_entity_versions(
        entity_type=EntityType.CLAIM,
        entity_id=claim.claim_id,
        from_version=1,
        to_version=2,
    )
    assert diff.changed_fields["statement"] == {
        "before": "The phenotype is stable.",
        "after": "The phenotype is state dependent.",
    }
    assert diff.changed_fields["confidence"] == {"before": 40.0, "after": 65.0}


def test_graph_draft_commit_stamps_entity_version_with_committed_at():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Graph draft versioning", actor=actor)
    note = api.create_note(
        project_id=project.project_id,
        raw_content="Revise the claim after review.",
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Original graph-draft claim.",
        confidence=50,
        actor=actor,
    )
    change_set_id = uuid4()
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=change_set_id,
        sequence=1,
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.CLAIM,
        target_entity_id=claim.claim_id,
        payload={"statement": "Graph-draft revised claim."},
        status=GraphChangeOperationStatus.ACCEPTED,
    )
    api.graph_drafts.records.save_graph_change_set(
        GraphChangeSet(
            change_set_id=change_set_id,
            project_id=project.project_id,
            source_note_id=note.note_id,
            source_note_ids=[note.note_id],
            provider="openai",
            model="test-model",
            prompt_version="test-prompt",
            status=GraphChangeSetStatus.READY,
            operations=[operation],
        )
    )

    committed = api.commit_graph_change_set(
        change_set_id,
        message="Commit graph draft version update",
        actor=actor,
    )

    versions = api.list_entity_versions(
        entity_type=EntityType.CLAIM,
        entity_id=claim.claim_id,
    )
    assert versions[-1].change_set_id == change_set_id
    assert versions[-1].committed_at == committed.committed_at
    assert versions[-1].snapshot["statement"] == "Graph-draft revised claim."


def test_question_version_routes_return_snapshots_and_diff(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project = client.post(
        "/projects",
        json={"name": "Question version routes"},
        headers=admin_auth_headers,
    ).json()["data"]
    texts = ["Initial question?", "Updated question?", "Final question?"]
    question = client.post(
        "/questions",
        json={
            "project_id": project["project_id"],
            "text": texts[0],
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    path = f"/questions/{question['question_id']}"
    for text in texts[1:]:
        response = client.patch(path, json={"text": text}, headers=admin_auth_headers)
        assert response.status_code == 200, response.text

    _check_history(client, admin_auth_headers, path, "text", texts)


def _check_history(client, headers, path, field, expected):
    versions = client.get(f"{path}/versions", headers=headers)
    assert versions.status_code == 200, versions.text
    history = versions.json()
    assert history["meta"]["total"] == len(expected)
    assert [item["snapshot"][field] for item in history["data"]] == expected
    for offset in range(len(expected) + 1):
        page = client.get(
            f"{path}/versions", params={"limit": 1, "offset": offset}, headers=headers
        ).json()
        assert page["meta"]["total"] == len(expected)
        assert page["data"] == history["data"][offset : offset + 1]

    for start, end in [(1, 2), (2, 3), (1, 3)]:
        diff = client.get(
            f"{path}/versions/diff",
            params={"from_version": start, "to_version": end},
            headers=headers,
        )
        assert diff.status_code == 200, diff.text
        assert diff.json()["data"]["changed_fields"][field] == {
            "before": expected[start - 1],
            "after": expected[end - 1],
        }


def test_claim_version_routes_return_snapshots_and_diff(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    project = client.post(
        "/projects",
        json={"name": "Claim version routes"},
        headers=admin_auth_headers,
    ).json()["data"]
    statements = ["Initial route claim.", "Updated route claim.", "Final route claim."]
    claim = client.post(
        "/claims",
        json={
            "project_id": project["project_id"],
            "statement": statements[0],
            "confidence": 30,
        },
        headers=admin_auth_headers,
    ).json()["data"]
    for statement in statements[1:]:
        response = client.patch(
            f"/claims/{claim['claim_id']}",
            json={"statement": statement, "confidence": 70},
            headers=admin_auth_headers,
        )
        assert response.status_code == 200, response.text

    _check_history(
        client, admin_auth_headers, f"/claims/{claim['claim_id']}", "statement", statements
    )
