import hashlib
import json
from uuid import UUID, uuid4

import pytest

from lab_tracker.errors import NotFoundError, ValidationError
from lab_tracker.models import (
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    ExternalArtifactReference,
    QuestionStatus,
    QuestionType,
)
from lab_tracker.provenance_ingestion import (
    EXTERNAL_ARTIFACTS_METADATA_KEY,
    encode_external_artifacts,
)
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


def _external_artifact(
    uri: str = "s3://lab-bucket/acquisitions/run-001/manifest.json",
    content_hash: str = "sha256:manifest001",
) -> ExternalArtifactReference:
    return ExternalArtifactReference(
        source_system="s3",
        uri=uri,
        content_hash=content_hash,
        metadata={"file_count": 12, "total_size_bytes": 1024},
    )


def _legacy_commit_hash(
    *,
    files: list[DatasetFile],
    metadata: dict[str, str],
    primary_question_id: UUID,
) -> str:
    payload = {
        "files": sorted(
            ({"path": file.path, "checksum": file.checksum} for file in files),
            key=lambda item: (item["path"], item["checksum"]),
        ),
        "metadata": {key: metadata[key] for key in sorted(metadata)},
        "nwb_metadata": {},
        "bids_metadata": {},
        "question_links": [
            {
                "question_id": str(primary_question_id),
                "role": "primary",
                "outcome_status": "unknown",
            }
        ],
        "note_ids": [],
        "source_session_id": None,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def test_commit_hash_is_content_addressed():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="What is the baseline distribution?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(
        files=[DatasetFile(path="data.csv", checksum="abc123")],
        metadata={"run": "1"},
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    original_hash = dataset.commit_hash
    dataset_clone = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    assert dataset_clone.commit_hash == original_hash
    updated_manifest = DatasetCommitManifestInput(
        files=[
            DatasetFile(path="data.csv", checksum="abc123"),
            DatasetFile(path="meta.json", checksum="def456"),
        ],
        metadata={"run": "1"},
    )
    updated = api.update_dataset(
        dataset.dataset_id,
        commit_manifest=updated_manifest,
        actor=actor,
    )
    assert updated.commit_hash != original_hash


def test_external_artifacts_are_content_addressed_deterministically():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="What is the external run identity?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    first_artifact = _external_artifact(
        uri="s3://lab-bucket/acquisitions/run-001/manifest.json",
        content_hash="sha256:manifest001",
    )
    second_artifact = _external_artifact(
        uri="datalad://lab/run-001?commit=abc123",
        content_hash="sha256:manifest002",
    )

    first = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=DatasetCommitManifestInput(
            external_artifacts=[second_artifact, first_artifact]
        ),
        actor=actor,
    )
    reordered = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=DatasetCommitManifestInput(
            external_artifacts=[first_artifact, second_artifact]
        ),
        actor=actor,
    )
    changed = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=DatasetCommitManifestInput(
            external_artifacts=[
                first_artifact,
                _external_artifact(
                    uri=second_artifact.uri,
                    content_hash="sha256:changed",
                ),
            ]
        ),
        actor=actor,
    )

    assert reordered.commit_hash == first.commit_hash
    assert changed.commit_hash != first.commit_hash


def test_duplicate_legacy_external_artifact_metadata_preserves_hash_shape():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can legacy duplicate external references keep their hash?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    artifact = _external_artifact()
    files = [DatasetFile(path="data.csv", checksum="abc123")]
    metadata = {EXTERNAL_ARTIFACTS_METADATA_KEY: encode_external_artifacts([artifact, artifact])}

    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=DatasetCommitManifestInput(files=files, metadata=metadata),
        actor=actor,
    )

    assert dataset.commit_manifest.external_artifacts == [artifact]
    assert dataset.commit_hash == _legacy_commit_hash(
        files=files,
        metadata=metadata,
        primary_question_id=question.question_id,
    )


def test_dataset_commit_manifest_preserves_nwb_metadata_keys():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="What is the baseline distribution?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(
        files=[DatasetFile(path="data.nwb", checksum="abc123")],
        nwb_metadata={"Identifier": "nwb-001", "Session Description": "baseline"},
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    assert dataset.commit_manifest.nwb_metadata == {
        "Identifier": "nwb-001",
        "Session Description": "baseline",
    }


def test_dataset_commit_manifest_preserves_bids_metadata_keys():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is the signal stable?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(
        files=[DatasetFile(path="dataset_description.json", checksum="abc123")],
        bids_metadata={"Name": "Example Dataset"},
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    assert dataset.commit_manifest.bids_metadata == {"Name": "Example Dataset"}


def test_dataset_commit_manifest_does_not_split_prefixed_metadata():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Did the rig pass QA?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    manifest = DatasetCommitManifestInput(
        files=[DatasetFile(path="rig.nwb", checksum="abc123")],
        metadata={
            "nwb.identifier": "rig-001",
            "nwb.session_description": "qa session",
            "nwb.session_start_time": "2024-01-02T00:00:00Z",
            "bids.Name": "Rig Dataset",
            "bids.BIDSVersion": "1.8.0",
            "run": "7",
        },
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=manifest,
        actor=actor,
    )
    assert dataset.commit_manifest.metadata == {
        "nwb.identifier": "rig-001",
        "nwb.session_description": "qa session",
        "nwb.session_start_time": "2024-01-02T00:00:00Z",
        "bids.Name": "Rig Dataset",
        "bids.BIDSVersion": "1.8.0",
        "run": "7",
    }
    assert dataset.commit_manifest.nwb_metadata == {}
    assert dataset.commit_manifest.bids_metadata == {}


def _manifest_note_fixture():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Manifest notes", actor=actor)
    other_project = api.create_project("Someone else's notes", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Which notes explain this dataset?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    own_note = api.create_note(
        project_id=project.project_id,
        raw_content="Rig drifted after lunch.",
        actor=actor,
    )
    foreign_note = api.create_note(
        project_id=other_project.project_id,
        raw_content="Different project entirely.",
        actor=actor,
    )
    return api, actor, project, question, own_note, foreign_note


def _manifest_with_notes(*note_ids: UUID) -> DatasetCommitManifestInput:
    return DatasetCommitManifestInput(
        files=[DatasetFile(path="data.csv", checksum="abc123")],
        note_ids=list(note_ids),
    )


@pytest.mark.parametrize("status", [DatasetStatus.STAGED, DatasetStatus.COMMITTED])
def test_dataset_manifest_rejects_nonexistent_and_cross_project_note_ids(status):
    api, actor, project, question, _own_note, foreign_note = _manifest_note_fixture()

    with pytest.raises(NotFoundError, match="Dataset manifest note does not exist."):
        api.create_dataset(
            project_id=project.project_id,
            primary_question_id=question.question_id,
            status=status,
            commit_manifest=_manifest_with_notes(uuid4()),
            actor=actor,
        )
    with pytest.raises(
        ValidationError,
        match="Dataset manifest notes must belong to the same project.",
    ):
        api.create_dataset(
            project_id=project.project_id,
            primary_question_id=question.question_id,
            status=status,
            commit_manifest=_manifest_with_notes(foreign_note.note_id),
            actor=actor,
        )
    assert api.list_datasets(project_id=project.project_id) == []


def test_dataset_manifest_update_rejects_cross_project_and_missing_note_ids():
    api, actor, project, question, own_note, foreign_note = _manifest_note_fixture()
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=_manifest_with_notes(own_note.note_id),
        actor=actor,
    )
    assert dataset.commit_manifest.note_ids == [own_note.note_id]

    with pytest.raises(
        ValidationError,
        match="Dataset manifest notes must belong to the same project.",
    ):
        api.update_dataset(
            dataset.dataset_id,
            commit_manifest=_manifest_with_notes(own_note.note_id, foreign_note.note_id),
            actor=actor,
        )
    with pytest.raises(NotFoundError, match="Dataset manifest note does not exist."):
        api.update_dataset(
            dataset.dataset_id,
            commit_manifest=_manifest_with_notes(uuid4()),
            actor=actor,
        )
    assert api.get_dataset(dataset.dataset_id).commit_manifest.note_ids == [own_note.note_id]

    committed = api.update_dataset(
        dataset.dataset_id,
        status=DatasetStatus.COMMITTED,
        actor=actor,
    )
    assert committed.commit_manifest.note_ids == [own_note.note_id]


def test_dataset_commit_requires_evidence_source():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is there any data to commit?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    with pytest.raises(
        ValidationError,
        match="At least one file or external artifact is required to commit a dataset.",
    ):
        api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)


def test_dataset_commit_accepts_external_artifact_without_file_attachment():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can large external runs be committed by reference?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )

    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        status=DatasetStatus.COMMITTED,
        commit_manifest=DatasetCommitManifestInput(external_artifacts=[_external_artifact()]),
        actor=actor,
    )

    assert dataset.status == DatasetStatus.COMMITTED
    assert dataset.commit_manifest.files == []
    assert dataset.commit_manifest.external_artifacts == [_external_artifact()]


def test_dataset_update_commit_accepts_legacy_external_artifact_metadata():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can legacy external artifacts commit on update?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    artifact = _external_artifact()
    legacy_manifest = DatasetCommitManifestInput(
        metadata={EXTERNAL_ARTIFACTS_METADATA_KEY: encode_external_artifacts([artifact])}
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=legacy_manifest,
        actor=actor,
    )

    committed = api.update_dataset(
        dataset.dataset_id,
        status=DatasetStatus.COMMITTED,
        commit_manifest=legacy_manifest,
        actor=actor,
    )

    assert committed.status == DatasetStatus.COMMITTED
    assert committed.commit_manifest.files == []
    assert committed.commit_manifest.external_artifacts == [artifact]


def test_dataset_manifest_rejects_duplicate_external_artifact_reference():
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can duplicate external references be rejected?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    artifact = _external_artifact()

    with pytest.raises(ValidationError, match="Duplicate external artifact reference"):
        api.create_dataset(
            project_id=project.project_id,
            primary_question_id=question.question_id,
            commit_manifest=DatasetCommitManifestInput(external_artifacts=[artifact, artifact]),
            actor=actor,
        )
