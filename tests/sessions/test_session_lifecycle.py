import pytest

from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    QuestionStatus,
    QuestionType,
    SessionStatus,
    SessionType,
)
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


def test_session_creation_starts_active_without_end_time():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)

    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )

    assert session.status == SessionStatus.ACTIVE
    assert session.ended_at is None


def test_promote_operational_session_to_dataset():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Did the rig pass QA?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(files=[DatasetFile(path="rig.log", checksum="qa123")])
    dataset = api.promote_operational_session_to_dataset(
        session.session_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    assert dataset.commit_manifest.source_session_id == session.session_id
    assert dataset.status == DatasetStatus.COMMITTED
    assert dataset.project_id == project.project_id


def test_promote_operational_session_to_scientific():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is this now a scientific run?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )

    promoted = api.promote_operational_session(
        session.session_id,
        primary_question_id=question.question_id,
        actor=actor,
    )

    assert promoted.session_id == session.session_id
    assert promoted.session_type == SessionType.SCIENTIFIC
    assert promoted.primary_question_id == question.question_id


def test_closed_operational_session_cannot_be_promoted():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can this session still be promoted?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )
    api.update_session(session.session_id, status=SessionStatus.CLOSED, actor=actor)

    with pytest.raises(ValidationError):
        api.promote_operational_session(
            session.session_id,
            primary_question_id=question.question_id,
            actor=actor,
        )

    with pytest.raises(ValidationError):
        api.promote_operational_session_to_dataset(
            session.session_id,
            primary_question_id=question.question_id,
            commit_manifest=DatasetCommitManifestInput(
                files=[DatasetFile(path="rig.log", checksum="qa123")]
            ),
            actor=actor,
        )


def test_session_cannot_be_reopened_after_closing():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )
    api.update_session(session.session_id, status=SessionStatus.CLOSED, actor=actor)

    with pytest.raises(ValidationError):
        api.update_session(session.session_id, status=SessionStatus.ACTIVE, actor=actor)


def test_active_session_cannot_set_end_time_without_closing():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )

    with pytest.raises(ValidationError):
        api.update_session(
            session.session_id,
            ended_at=api.get_session(session.session_id).started_at,
            actor=actor,
        )


def test_session_link_code_roundtrip():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )
    assert session.link_code
    assert session.link_code.isupper()
    assert len(session.link_code) == 26
    resolved = api.get_session_by_link_code(session.link_code)
    assert resolved.session_id == session.session_id
    with pytest.raises(ValidationError):
        api.get_session_by_link_code("not-a-link-code")


def test_scientific_session_requires_question():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    with pytest.raises(ValidationError):
        api.create_session(
            project_id=project.project_id,
            session_type=SessionType.SCIENTIFIC,
            actor=actor,
        )


def test_operational_session_disallows_primary_question():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is this a maintenance session?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    with pytest.raises(ValidationError):
        api.create_session(
            project_id=project.project_id,
            session_type=SessionType.OPERATIONAL,
            primary_question_id=question.question_id,
            actor=actor,
        )
