from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest

from lab_tracker.auth import AuthContext, Role
from lab_tracker.db_models import UserModel
from lab_tracker.errors import ConflictError, NotFoundError, ValidationError
from lab_tracker.models import (
    ClaimStatus,
    EntityOrigin,
    ProjectMembershipRole,
)
from lab_tracker.services.evidence_bundle_service import (
    CreateAnalysisIntent,
    CreateClaimIntent,
    CreateDatasetIntent,
    CreateSourceNoteIntent,
    EvidenceBundleUploadIntent,
    ExistingSourceNoteIntent,
    ExistingVisualizationIntent,
    RecordEvidenceBundleCommand,
)
from tests.support.api import repository_backed_api


def _actor() -> AuthContext:
    return AuthContext(user_id=uuid4(), role=Role.ADMIN)


def _project_and_question(api, actor):  # noqa: ANN001
    project = api.create_project("Direct bundle", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Will a late bundle failure roll back?",
        question_type="descriptive",
        status="active",
        actor=actor,
    )
    return project, question


def test_direct_bundle_rolls_back_entities_after_late_execution_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = repository_backed_api()
    actor = _actor()
    project, question = _project_and_question(api, actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        dataset=CreateDatasetIntent(),
        analysis=CreateAnalysisIntent(
            dataset_ids=(),
            method_hash="method-v1",
            code_version="code-v1",
        ),
        claim=CreateClaimIntent(statement="Late failure", confidence=75),
        dry_run=False,
        idempotency_key="direct-late-failure",
    )

    def fail_claim(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("simulated late claim failure")

    with monkeypatch.context() as fault:
        fault.setattr(api.claims, "create_claim", fail_claim)
        with pytest.raises(RuntimeError, match="simulated late claim failure"):
            api.record_evidence_bundle(command, actor=actor)

    assert api.list_datasets(project_id=project.project_id) == []
    assert api.list_analyses(project_id=project.project_id) == []
    saved = api.record_evidence_bundle(command, actor=actor)
    assert saved.outcome == "created"
    assert api.get_claim(saved.component_ids.claim_id).statement == "Late failure"


@pytest.mark.parametrize("conflict", [False, True])
def test_simultaneous_saves_keep_only_the_winning_note(monkeypatch, conflict):
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Concurrent bundles", actor=actor)
    original = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        source_note=CreateSourceNoteIntent(raw_content="First submission"),
        dry_run=False,
        idempotency_key="shared-key",
    )
    saved = api.record_evidence_bundle(original, actor=actor)
    # Simulate the initial read just before the other submission commits.
    # The database handles the actual conflict and rollback.
    bundles = api.evidence_bundles.repository.evidence_bundles
    lookup = bundles.get_by_key

    def stale_lookup(**_):
        monkeypatch.setattr(bundles, "get_by_key", lookup)
        return None

    monkeypatch.setattr(bundles, "get_by_key", stale_lookup)
    if conflict:
        different = replace(
            original, source_note=CreateSourceNoteIntent(raw_content="A different note")
        )
        with pytest.raises(ConflictError):
            api.record_evidence_bundle(different, actor=actor)
    else:
        retry = api.record_evidence_bundle(original, actor=actor)
        assert retry.outcome == "reused"
        assert retry.component_ids == saved.component_ids

    (note,) = api.list_notes(project_id=project.project_id)
    assert note.note_id == saved.component_ids.source_note_id
    assert note.raw_content == "First submission"


def test_rejected_claim_leaves_no_dataset_and_the_bundle_can_be_corrected() -> None:
    api = repository_backed_api()
    actor = _actor()
    project, question = _project_and_question(api, actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        dataset=CreateDatasetIntent(),
        claim=CreateClaimIntent(
            statement="Invalid rejected claim",
            confidence=50,
            status="rejected",
        ),
        dry_run=False,
        idempotency_key="prepare-before-write",
    )

    with pytest.raises(ValidationError, match="terminal_reason"):
        api.record_evidence_bundle(command, actor=actor)

    assert api.list_datasets(project_id=project.project_id) == []
    assert api.list_claims(project_id=project.project_id) == []
    corrected = replace(command, claim=CreateClaimIntent(statement="Corrected", confidence=50))
    saved = api.record_evidence_bundle(corrected, actor=actor)
    (dataset,) = api.list_datasets(project_id=project.project_id)
    assert dataset.dataset_id == saved.component_ids.dataset_id
    assert api.get_claim(saved.component_ids.claim_id).statement == "Corrected"


@pytest.mark.parametrize("dry_run", [True, False])
def test_direct_bundle_rejects_supported_claim_without_evidence(
    dry_run: bool,
) -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Unsupported direct bundle", actor=actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        claim=CreateClaimIntent(
            statement="Unbacked bundle claim",
            confidence=80,
            status=ClaimStatus.SUPPORTED,
        ),
        dry_run=dry_run,
        idempotency_key=None if dry_run else "unsupported-direct-bundle",
    )

    with pytest.raises(ValidationError, match="Supported claims require"):
        api.record_evidence_bundle(command, actor=actor)

    assert api.list_claims(project_id=project.project_id) == []
    assert api.evidence_bundles.repository.evidence_bundles.list() == []


def test_direct_bundle_rejects_reserved_metadata_key() -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Direct reserved key", actor=actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        source_note=CreateSourceNoteIntent(
            raw_content="Do not persist the key",
            metadata=(("lab_tracker_evidence_bundle_idempotency_key", "secret"),),
        ),
        dry_run=False,
        idempotency_key="secret",
    )

    with pytest.raises(ValidationError, match="reserved"):
        api.record_evidence_bundle(command, actor=actor)

    assert api.list_notes(project_id=project.project_id) == []


@pytest.mark.parametrize(
    "key,upload",
    [
        ("x" * 201, None),
        (
            "valid-key",
            EvidenceBundleUploadIntent(
                checksum_sha256="not-a-checksum",
                size_bytes=1,
                filename="figure.png",
                content_type="image/png",
            ),
        ),
        (
            "valid-key",
            EvidenceBundleUploadIntent(
                checksum_sha256="a" * 64,
                size_bytes=0,
                filename="figure.png",
                content_type="image/png",
            ),
        ),
        (
            "valid-key",
            EvidenceBundleUploadIntent(
                checksum_sha256="a" * 64,
                size_bytes=1,
                filename="figure.svg",
                content_type="image/svg+xml",
            ),
        ),
    ],
)
def test_direct_bundle_enforces_key_and_upload_intent_bounds(
    key: str,
    upload: EvidenceBundleUploadIntent | None,
) -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Direct boundary validation", actor=actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        source_note=(
            CreateSourceNoteIntent(raw_content="Boundary check") if upload is None else None
        ),
        visualization=(
            ExistingVisualizationIntent(
                visualization_id=uuid4(),
                upload_intent=upload,
            )
            if upload is not None
            else None
        ),
        dry_run=False,
        idempotency_key=key,
    )

    with pytest.raises(ValidationError):
        api.record_evidence_bundle(command, actor=actor)


@pytest.mark.parametrize("dry_run", [True, False])
def test_direct_bundle_rejects_upload_intent_larger_than_the_upload_limit(
    dry_run: bool,
) -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Oversized upload intent", actor=actor)
    max_bytes = api.evidence_bundles._context.active_settings().max_upload_bytes
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        visualization=ExistingVisualizationIntent(
            visualization_id=uuid4(),
            upload_intent=EvidenceBundleUploadIntent(
                checksum_sha256="a" * 64,
                size_bytes=max_bytes + 1,
                filename="figure.png",
                content_type="image/png",
            ),
        ),
        dry_run=dry_run,
        idempotency_key="oversized-upload",
    )

    with pytest.raises(ValidationError, match="upload limit"):
        api.record_evidence_bundle(command, actor=actor)


def test_direct_bundle_rejects_an_ambient_application_transaction() -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Outermost bundle boundary", actor=actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        source_note=CreateSourceNoteIntent(raw_content="Must own the boundary"),
        dry_run=False,
        idempotency_key="outermost-only",
    )

    with (
        api.projects.application_transaction(),
        pytest.raises(RuntimeError, match="outer application transaction"),
    ):
        api.record_evidence_bundle(command, actor=actor)

    assert api.list_notes(project_id=project.project_id) == []


def test_keyed_dry_run_reuses_or_conflicts_without_mutating() -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Keyed dry-run parity", actor=actor)
    committed = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        source_note=CreateSourceNoteIntent(raw_content="Canonical evidence"),
        dry_run=False,
        idempotency_key="keyed-preview",
    )
    created = api.record_evidence_bundle(committed, actor=actor)
    note_count = len(api.list_notes(project_id=project.project_id))
    record_count = len(api.evidence_bundles.repository.evidence_bundles.list())

    reused = api.record_evidence_bundle(replace(committed, dry_run=True), actor=actor)
    with pytest.raises(ConflictError, match="conflicting fields"):
        api.record_evidence_bundle(
            replace(
                committed,
                source_note=CreateSourceNoteIntent(raw_content="Different evidence"),
                dry_run=True,
            ),
            actor=actor,
        )

    assert reused.outcome == "reused"
    assert reused.component_ids == created.component_ids
    assert len(api.list_notes(project_id=project.project_id)) == note_count
    assert len(api.evidence_bundles.repository.evidence_bundles.list()) == record_count


def test_non_admin_cannot_distinguish_foreign_and_missing_component_ids() -> None:
    api = repository_backed_api()
    admin = _actor()
    visible_project = api.create_project("Visible bundle project", actor=admin)
    hidden_project = api.create_project("Hidden bundle project", actor=admin)
    hidden_note = api.create_note(
        hidden_project.project_id,
        "Hidden source note",
        actor=admin,
    )
    contributor = AuthContext(user_id=uuid4(), role=Role.VIEWER)
    _, session = api._test_resources  # type: ignore[attr-defined]
    session.add(
        UserModel(
            user_id=str(contributor.user_id),
            username=f"bundle-contributor-{contributor.user_id.hex}",
            password_hash="unused",
            role=Role.VIEWER.value,
        )
    )
    session.commit()
    api.upsert_project_membership(
        visible_project.project_id,
        contributor.user_id,
        ProjectMembershipRole.CONTRIBUTOR,
        actor=admin,
    )

    messages: list[str] = []
    for note_id in (hidden_note.note_id, uuid4()):
        with pytest.raises(NotFoundError) as exc_info:
            api.record_evidence_bundle(
                RecordEvidenceBundleCommand(
                    project_id=visible_project.project_id,
                    source_note=ExistingSourceNoteIntent(note_id=note_id),
                    dry_run=True,
                ),
                actor=contributor,
            )
        messages.append(str(exc_info.value))

    assert messages == [
        "Source note does not exist in the bundle project.",
        "Source note does not exist in the bundle project.",
    ]


def test_bundle_command_origin_is_stamped_on_created_entities() -> None:
    api = repository_backed_api()
    actor = _actor()
    project, question = _project_and_question(api, actor)
    command = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        dataset=CreateDatasetIntent(),
        analysis=CreateAnalysisIntent(
            dataset_ids=(),
            method_hash="method-v1",
            code_version="code-v1",
        ),
        claim=CreateClaimIntent(statement="Stamped claim", confidence=75),
        source_note=CreateSourceNoteIntent(raw_content="Stamped note"),
        dry_run=False,
        idempotency_key="origin-stamp",
        origin=EntityOrigin.AI_EXECUTED,
        origin_provider="Agent alpha",
    )

    result = api.record_evidence_bundle(command, actor=actor)

    ids = result.component_ids
    assert ids.dataset_id and ids.analysis_id and ids.claim_id and ids.source_note_id
    for entity in (
        api.get_dataset(ids.dataset_id),
        api.get_analysis(ids.analysis_id),
        api.get_claim(ids.claim_id),
        api.get_note(ids.source_note_id),
    ):
        assert entity.origin == EntityOrigin.AI_EXECUTED, type(entity).__name__
        assert entity.origin_provider == "Agent alpha", type(entity).__name__


def test_replay_with_different_origin_conflicts() -> None:
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Origin replay", actor=actor)
    committed = RecordEvidenceBundleCommand(
        project_id=project.project_id,
        source_note=CreateSourceNoteIntent(raw_content="Replayed evidence"),
        dry_run=False,
        idempotency_key="origin-replay",
        origin=EntityOrigin.USER,
    )
    created = api.record_evidence_bundle(committed, actor=actor)

    # The credential-derived provider is not part of the fingerprint...
    reused = api.record_evidence_bundle(
        replace(committed, origin_provider="Agent alpha"), actor=actor
    )
    # ...but a different declared origin is a conflicting request.
    with pytest.raises(ConflictError, match="conflicting fields"):
        api.record_evidence_bundle(
            replace(committed, origin=EntityOrigin.AI_EXECUTED), actor=actor
        )

    assert reused.outcome == "reused"
    assert reused.component_ids == created.component_ids
    assert len(api.list_notes(project_id=project.project_id)) == 1
