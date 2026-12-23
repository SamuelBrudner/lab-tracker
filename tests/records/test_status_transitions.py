from uuid import uuid4

import pytest

from lab_tracker.auth import AuthContext, Role
from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    AnalysisStatus,
    ClaimStatus,
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    QuestionStatus,
    QuestionType,
    SessionStatus,
)
from lab_tracker.services.shared import (
    _ensure_analysis_status_transition,
    _ensure_claim_status_transition,
    _ensure_dataset_status_transition,
    _ensure_question_status_transition,
    _ensure_session_status_transition,
)
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


@pytest.mark.parametrize(
    ("ensure_transition", "current_status", "next_status"),
    [
        (
            _ensure_question_status_transition,
            QuestionStatus.STAGED,
            QuestionStatus.ACTIVE,
        ),
        (
            _ensure_dataset_status_transition,
            DatasetStatus.STAGED,
            DatasetStatus.COMMITTED,
        ),
        (
            _ensure_session_status_transition,
            SessionStatus.ACTIVE,
            SessionStatus.CLOSED,
        ),
        (
            _ensure_analysis_status_transition,
            AnalysisStatus.STAGED,
            AnalysisStatus.COMMITTED,
        ),
        (
            _ensure_claim_status_transition,
            ClaimStatus.PROPOSED,
            ClaimStatus.TESTING,
        ),
        (
            _ensure_claim_status_transition,
            ClaimStatus.TESTING,
            ClaimStatus.SUPPORTED,
        ),
    ],
)
def test_status_transition_wrappers_allow_existing_valid_transitions(
    ensure_transition,
    current_status,
    next_status,
):
    ensure_transition(current_status, next_status)


@pytest.mark.parametrize(
    ("ensure_transition", "current_status", "next_status", "message"),
    [
        (
            _ensure_question_status_transition,
            QuestionStatus.ACTIVE,
            QuestionStatus.STAGED,
            "Question status cannot transition from active to staged.",
        ),
        (
            _ensure_dataset_status_transition,
            DatasetStatus.ARCHIVED,
            DatasetStatus.COMMITTED,
            "Dataset status cannot transition from archived to committed.",
        ),
        (
            _ensure_session_status_transition,
            SessionStatus.CLOSED,
            SessionStatus.ACTIVE,
            "Session status cannot transition from closed to active.",
        ),
        (
            _ensure_analysis_status_transition,
            AnalysisStatus.ARCHIVED,
            AnalysisStatus.COMMITTED,
            "Analysis status cannot transition from archived to committed.",
        ),
        (
            _ensure_claim_status_transition,
            ClaimStatus.SUPPORTED,
            ClaimStatus.REJECTED,
            "Claim status cannot transition from supported to rejected.",
        ),
    ],
)
def test_status_transition_wrappers_preserve_invalid_transition_messages(
    ensure_transition,
    current_status,
    next_status,
    message,
):
    with pytest.raises(ValidationError, match=message):
        ensure_transition(current_status, next_status)


# --- M69: questions reach superseded only through the refactor command --------


def _question_api():
    api = repository_backed_api()
    actor = AuthContext(user_id=uuid4(), role=Role.ADMIN)
    project = api.create_project("Question invariants", actor=actor)
    return api, actor, project.project_id


@pytest.mark.parametrize("current_status", [QuestionStatus.STAGED, QuestionStatus.ACTIVE])
def test_plain_status_update_cannot_supersede_a_question(current_status):
    api, actor, project_id = _question_api()
    question = api.create_question(
        project_id=project_id,
        text="Does a plain PATCH supersede?",
        question_type=QuestionType.DESCRIPTIVE,
        status=current_status,
        actor=actor,
    )

    with pytest.raises(ValidationError, match="refactor"):
        api.update_question(
            question.question_id,
            status=QuestionStatus.SUPERSEDED,
            actor=actor,
        )

    stored = api.get_question(question.question_id)
    assert stored.status == current_status
    assert stored.superseded_by_question_id is None


@pytest.mark.parametrize(
    ("status", "terminal_reason", "message"),
    [
        (QuestionStatus.SUPERSEDED, None, "refactor"),
        (
            QuestionStatus.ANSWERED,
            None,
            "Question status cannot transition from staged to answered.",
        ),
    ],
)
def test_question_create_runs_the_transition_table_from_staged(
    status,
    terminal_reason,
    message,
):
    api, actor, project_id = _question_api()

    with pytest.raises(ValidationError, match=message):
        api.create_question(
            project_id=project_id,
            text="Can I start already finished?",
            question_type=QuestionType.DESCRIPTIVE,
            status=status,
            terminal_reason=terminal_reason,
            actor=actor,
        )
    assert api.list_questions(project_id=project_id) == []


@pytest.mark.parametrize(
    ("status", "terminal_reason"),
    [
        (QuestionStatus.STAGED, None),
        (QuestionStatus.ACTIVE, None),
        (QuestionStatus.ABANDONED, "Out of scope for this grant."),
    ],
)
def test_question_create_accepts_statuses_reachable_from_staged(status, terminal_reason):
    api, actor, project_id = _question_api()

    question = api.create_question(
        project_id=project_id,
        text="Which statuses can a new question start in?",
        question_type=QuestionType.DESCRIPTIVE,
        status=status,
        terminal_reason=terminal_reason,
        actor=actor,
    )

    assert question.status == status


def test_http_question_supersede_via_patch_or_create_is_rejected(
    client,
    admin_auth_headers,
):
    project = client.post("/projects", json={"name": "HTTP invariants"}, headers=admin_auth_headers)
    assert project.status_code == 201
    project_id = project.json()["data"]["project_id"]

    created = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Superseded from birth?",
            "question_type": "descriptive",
            "status": "superseded",
        },
        headers=admin_auth_headers,
    )
    assert created.status_code == 422
    answered = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Answered from birth?",
            "question_type": "descriptive",
            "status": "answered",
        },
        headers=admin_auth_headers,
    )
    assert answered.status_code == 422

    active = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Active question",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    )
    assert active.status_code == 201
    question_id = active.json()["data"]["question_id"]
    patched = client.patch(
        f"/questions/{question_id}",
        json={"status": "superseded"},
        headers=admin_auth_headers,
    )
    assert patched.status_code == 422
    assert "refactor" in patched.json()["error"]["message"]
    stored = client.get(f"/questions/{question_id}", headers=admin_auth_headers)
    assert stored.json()["data"]["status"] == "active"
    assert stored.json()["data"]["superseded_by_question_id"] is None


def test_question_status_superseded_is_terminal_and_active_to_staged_remains_disallowed():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Question Status Transitions", actor=actor)
    active = api.create_question(
        project_id=project.project_id,
        text="Active question",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    with pytest.raises(ValidationError, match="active to staged"):
        api.update_question(active.question_id, status=QuestionStatus.STAGED, actor=actor)

    result = api.refactor_question(
        active.question_id,
        replacement_text="Replacement question",
        replacement_question_type=QuestionType.DESCRIPTIVE,
        replacement_status=QuestionStatus.ACTIVE,
        reason="Retire the old wording.",
        actor=actor,
    )
    with pytest.raises(ValidationError, match="superseded to active"):
        api.update_question(
            result.source_question.question_id,
            status=QuestionStatus.ACTIVE,
            actor=actor,
        )


def test_terminal_status_transitions_require_and_persist_reason():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Terminal transition lessons", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Does the effect survive the control?",
        question_type=QuestionType.HYPOTHESIS_DRIVEN,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    with pytest.raises(ValidationError, match="terminal_reason is required"):
        api.update_question(question.question_id, status=QuestionStatus.ABANDONED, actor=actor)
    abandoned = api.update_question(
        question.question_id,
        status=QuestionStatus.ABANDONED,
        terminal_reason="  Control erased the effect.  ",
        actor=actor,
    )
    assert abandoned.terminal_reason == "Control erased the effect."

    data_question = api.create_question(
        project_id=project.project_id,
        text="Dataset-bearing question",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(files=[DatasetFile(path="data.csv", checksum="abc123")])
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=data_question.question_id,
        commit_manifest=manifest,
        status=DatasetStatus.COMMITTED,
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-1",
        code_version="v1",
        status=AnalysisStatus.COMMITTED,
        actor=actor,
    )
    with pytest.raises(ValidationError, match="terminal_reason is required"):
        api.update_analysis(analysis.analysis_id, status=AnalysisStatus.ARCHIVED, actor=actor)
    archived_analysis = api.update_analysis(
        analysis.analysis_id,
        status=AnalysisStatus.ARCHIVED,
        terminal_reason="Pipeline parameters were invalid.",
        actor=actor,
    )
    assert archived_analysis.terminal_reason == "Pipeline parameters were invalid."

    with pytest.raises(ValidationError, match="terminal_reason is required"):
        api.update_dataset(dataset.dataset_id, status=DatasetStatus.ARCHIVED, actor=actor)
    archived_dataset = api.update_dataset(
        dataset.dataset_id,
        status=DatasetStatus.ARCHIVED,
        terminal_reason="Raw acquisition was corrupted.",
        actor=actor,
    )
    assert archived_dataset.terminal_reason == "Raw acquisition was corrupted."

    claim = api.create_claim(
        project_id=project.project_id,
        statement="The control had no effect.",
        confidence=0.7,
        actor=actor,
    )
    with pytest.raises(ValidationError, match="terminal_reason is required"):
        api.update_claim(claim.claim_id, status=ClaimStatus.REJECTED, actor=actor)
    rejected = api.update_claim(
        claim.claim_id,
        status=ClaimStatus.REJECTED,
        terminal_reason="New control analysis refuted the interpretation.",
        actor=actor,
    )
    assert rejected.terminal_reason == "New control analysis refuted the interpretation."


def test_terminal_reason_is_rejected_for_non_terminal_statuses():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Terminal reason guard", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is the field scoped to dead ends?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )

    with pytest.raises(ValidationError, match="can only be set"):
        api.update_question(
            question.question_id,
            status=QuestionStatus.ACTIVE,
            terminal_reason="Not a dead end.",
            actor=actor,
        )


def test_terminal_status_creation_requires_reason():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Terminal creation lessons", actor=actor)

    with pytest.raises(ValidationError, match="terminal_reason is required"):
        api.create_question(
            project_id=project.project_id,
            text="Known dead end",
            question_type=QuestionType.DESCRIPTIVE,
            status=QuestionStatus.ABANDONED,
            actor=actor,
        )
    created = api.create_question(
        project_id=project.project_id,
        text="Known dead end with lesson",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ABANDONED,
        terminal_reason="Prior data already invalidated it.",
        actor=actor,
    )
    assert created.terminal_reason == "Prior data already invalidated it."
