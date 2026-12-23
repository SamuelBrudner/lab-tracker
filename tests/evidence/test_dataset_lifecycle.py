import pytest

from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    QuestionLinkRole,
    QuestionStatus,
    QuestionType,
)
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


def test_project_question_dataset_flow():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="What is the baseline distribution?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    assert dataset.primary_question_id == question.question_id
    assert any(link.role == QuestionLinkRole.PRIMARY for link in dataset.question_links)
    assert dataset.commit_hash
    assert dataset.commit_manifest.question_links == dataset.question_links


def test_dataset_requires_primary_question():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    with pytest.raises(ValidationError):
        api.create_dataset(
            project_id=project.project_id,
            primary_question_id=None,  # type: ignore[arg-type]
            actor=actor,
        )


def test_dataset_commit_requires_active_question():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is the signal stable?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(files=[DatasetFile(path="data.csv", checksum="abc123")])
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    with pytest.raises(ValidationError):
        api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
    api.update_question(question.question_id, status=QuestionStatus.ACTIVE, actor=actor)
    committed = api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
    assert committed.status == DatasetStatus.COMMITTED


def test_committed_dataset_is_immutable():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Does activity drift?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(files=[DatasetFile(path="data.csv", checksum="abc123")])
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
    with pytest.raises(ValidationError):
        api.update_dataset(
            dataset.dataset_id,
            commit_manifest=DatasetCommitManifestInput(
                files=[DatasetFile(path="data.csv", checksum="abc123")],
                metadata={"extra": "1"},
            ),
            actor=actor,
        )
    with pytest.raises(ValidationError):
        api.update_dataset(
            dataset.dataset_id,
            question_links=dataset.question_links,
            actor=actor,
        )
    with pytest.raises(ValidationError):
        api.update_dataset(dataset.dataset_id, commit_hash="deadbeef", actor=actor)
    archived = api.update_dataset(
        dataset.dataset_id,
        status=DatasetStatus.ARCHIVED,
        terminal_reason="Archive immutable dataset for transition coverage.",
        actor=actor,
    )
    assert archived.status == DatasetStatus.ARCHIVED


def test_archived_dataset_cannot_be_recommitted():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can an archived dataset be recommitted?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(files=[DatasetFile(path="data.csv", checksum="abc123")])
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
    api.update_dataset(
        dataset.dataset_id,
        status=DatasetStatus.ARCHIVED,
        terminal_reason="Archive before recommit regression check.",
        actor=actor,
    )

    with pytest.raises(ValidationError):
        api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
