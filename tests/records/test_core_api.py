import hashlib
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from lab_tracker.auth import AuthContext, AuthService, Role
from lab_tracker.db_models import ExplorationNodeModel
from lab_tracker.errors import AuthError, NotFoundError, ValidationError
from lab_tracker.models import (
    AnalysisStatus,
    ClaimStatus,
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    EntityOrigin,
    EntityRef,
    EntityType,
    ExplorationNodeStatus,
    ExplorationNodeType,
    ExternalArtifactReference,
    GraphChangeSet,
    GraphChangeSetStatus,
    QuestionLinkRole,
    QuestionStatus,
    QuestionType,
    SessionStatus,
    SessionType,
)
from lab_tracker.provenance_ingestion import (
    EXTERNAL_ARTIFACTS_METADATA_KEY,
    encode_external_artifacts,
)
from tests.support.api import repository_backed_api


def _actor(role: Role = Role.ADMIN) -> AuthContext:
    return AuthContext(user_id=uuid4(), role=role)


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


def test_project_question_dataset_flow():
    api = repository_backed_api()
    actor = _actor()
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


def test_direct_claim_and_visualization_writes_record_creator_and_user_origin():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Origin Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="What should be attributed directly?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-v1",
        code_version="code-v1",
        actor=actor,
    )

    claim = api.create_claim(
        project_id=project.project_id,
        statement="Direct claims carry their creator.",
        confidence=90,
        actor=actor,
    )
    visualization = api.create_visualization(
        analysis_id=analysis.analysis_id,
        viz_type="line",
        file_path="/tmp/figure.png",
        related_claim_ids=[claim.claim_id],
        actor=actor,
    )

    assert claim.created_by == str(actor.user_id)
    assert claim.origin == EntityOrigin.USER
    assert claim.change_set_id is None
    assert visualization.created_by == str(actor.user_id)
    assert visualization.origin == EntityOrigin.USER
    assert visualization.change_set_id is None


def test_claims_track_falsification_plan_and_testing_status():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Falsification Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Does the manipulation alter tuning?",
        question_type=QuestionType.HYPOTHESIS_DRIVEN,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )

    claim = api.create_claim(
        project_id=project.project_id,
        statement="The manipulation narrows tuning.",
        confidence=62,
        status=ClaimStatus.TESTING,
        falsification_criteria="No narrowing relative to paired controls.",
        verification_plan="Fit the tuning-width mixed model on the committed dataset.",
        refuting_outcome="The manipulation coefficient is >= 0.",
        supported_by_dataset_ids=[dataset.dataset_id],
        answers_question_ids=[question.question_id],
        actor=actor,
    )

    assert claim.status == ClaimStatus.TESTING
    assert claim.falsification_criteria == "No narrowing relative to paired controls."
    assert claim.verification_plan.startswith("Fit the tuning-width")
    assert claim.refuting_outcome == "The manipulation coefficient is >= 0."

    supported = api.update_claim(
        claim.claim_id,
        status=ClaimStatus.SUPPORTED,
        actor=actor,
    )
    assert supported.status == ClaimStatus.SUPPORTED
    assert supported.falsification_criteria == claim.falsification_criteria


def test_exploration_nodes_preserve_decisions_dead_ends_and_pivots():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Exploration Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Which analysis should carry the claim?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="The first analysis path was underpowered.",
        confidence=40,
        falsification_criteria="A larger sample rescues the effect.",
        supported_by_dataset_ids=[dataset.dataset_id],
        actor=actor,
    )

    decision = api.create_exploration_node(
        project_id=project.project_id,
        node_type=ExplorationNodeType.DECISION,
        title="Use paired bootstrap first",
        target=EntityRef(entity_type=EntityType.QUESTION, entity_id=question.question_id),
        choice="Paired bootstrap",
        alternatives_considered=["Mixed model", "Permutation test"],
        rationale="It matches the paired acquisition design.",
        actor=actor,
    )
    dead_end = api.create_exploration_node(
        project_id=project.project_id,
        node_type=ExplorationNodeType.DEAD_END,
        title="Bootstrap path underpowered",
        target=EntityRef(entity_type=EntityType.DATASET, entity_id=dataset.dataset_id),
        evidence_refs=[
            EntityRef(entity_type=EntityType.CLAIM, entity_id=claim.claim_id),
        ],
        hypothesis="Bootstrap confidence intervals would separate the groups.",
        failure_mode="Intervals were too wide for the observed sample size.",
        lesson="Use the mixed model before revisiting bootstrap summaries.",
        parent_node_ids=[decision.node_id],
        actor=actor,
    )
    pivot = api.create_exploration_node(
        project_id=project.project_id,
        node_type=ExplorationNodeType.PIVOT,
        title="Pivot to mixed model",
        target=EntityRef(entity_type=EntityType.QUESTION, entity_id=question.question_id),
        trigger="Dead-end bootstrap result",
        rationale="The model can borrow strength across cells.",
        invalidates_node_id=decision.node_id,
        parent_node_ids=[dead_end.node_id],
        also_depends_on_node_ids=[decision.node_id],
        actor=actor,
    )

    committed = api.update_exploration_node(
        dead_end.node_id,
        status=ExplorationNodeStatus.COMMITTED,
        actor=actor,
    )
    assert committed.status == ExplorationNodeStatus.COMMITTED

    nodes = api.list_exploration_nodes(project_id=project.project_id)
    by_id = {node.node_id: node for node in nodes}
    assert by_id[dead_end.node_id].parent_node_ids == [decision.node_id]
    assert by_id[pivot.node_id].also_depends_on_node_ids == [decision.node_id]
    assert by_id[pivot.node_id].invalidates_node_id == decision.node_id

    with pytest.raises(ValidationError, match="acyclic"):
        api.update_exploration_node(
            decision.node_id,
            parent_node_ids=[pivot.node_id],
            actor=actor,
        )


def _create_exploration_context():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Exploration Validation Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Which exploration path should carry forward?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="The initial analysis path was underpowered.",
        confidence=45,
        supported_by_dataset_ids=[dataset.dataset_id],
        actor=actor,
    )
    return api, actor, project, question, dataset, claim


def _create_decision_node(api, project, question, actor, *, title: str):
    return api.create_exploration_node(
        project_id=project.project_id,
        node_type=ExplorationNodeType.DECISION,
        title=title,
        target=EntityRef(entity_type=EntityType.QUESTION, entity_id=question.question_id),
        choice="Use the mixed model path",
        alternatives_considered=["Bootstrap", "Permutation test"],
        rationale="The model can represent the acquisition structure.",
        actor=actor,
    )


def test_exploration_nodes_reject_invalid_invalidation_shapes():
    api, actor, project, question, _dataset, claim = _create_exploration_context()
    decision = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Baseline decision",
    )

    with pytest.raises(ValidationError, match="exactly one"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.PIVOT,
            title="Pivot without an invalidation",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=question.question_id,
            ),
            trigger="A later run changed the interpretation.",
            rationale="We need to record why the path changed.",
            actor=actor,
        )

    with pytest.raises(ValidationError, match="exactly one"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.PIVOT,
            title="Pivot with two invalidations",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=question.question_id,
            ),
            trigger="Two old records appear stale.",
            rationale="This should be split into separate pivots.",
            invalidates_node_id=decision.node_id,
            invalidates_claim_id=claim.claim_id,
            actor=actor,
        )

    with pytest.raises(ValidationError, match="Only pivot"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.DECISION,
            title="Decision cannot invalidate",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=question.question_id,
            ),
            choice="Keep the current model",
            alternatives_considered=["Refit all sessions"],
            rationale="This is a decision, not a pivot.",
            invalidates_node_id=decision.node_id,
            actor=actor,
        )

    with pytest.raises(ValidationError, match="Only pivot"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.DEAD_END,
            title="Dead end cannot invalidate",
            target=EntityRef(entity_type=EntityType.CLAIM, entity_id=claim.claim_id),
            hypothesis="The stale claim could be invalidated here.",
            failure_mode="Dead ends record failure, not replacement.",
            lesson="Use a pivot to invalidate prior graph records.",
            invalidates_claim_id=claim.claim_id,
            actor=actor,
        )

    editable_decision = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Editable decision",
    )
    with pytest.raises(ValidationError, match="Only pivot"):
        api.update_exploration_node(
            editable_decision.node_id,
            invalidates_node_id=decision.node_id,
            actor=actor,
        )


def _create_pivot_node(api, project, question, actor, *, title: str, **invalidates):
    return api.create_exploration_node(
        project_id=project.project_id,
        node_type=ExplorationNodeType.PIVOT,
        title=title,
        target=EntityRef(entity_type=EntityType.QUESTION, entity_id=question.question_id),
        trigger="A later run changed the interpretation.",
        rationale="Recording why the path changed.",
        actor=actor,
        **invalidates,
    )


def test_invalidated_target_cannot_be_deleted_under_a_committed_pivot():
    api, actor, project, question, _dataset, _claim = _create_exploration_context()
    decision = _create_decision_node(api, project, question, actor, title="Old path")
    pivot = _create_pivot_node(
        api,
        project,
        question,
        actor,
        title="Pivot away from old path",
        invalidates_node_id=decision.node_id,
    )
    api.update_exploration_node(
        pivot.node_id, status=ExplorationNodeStatus.COMMITTED, actor=actor
    )

    # The pivot's exactly-one invalidation target cannot be deleted out from
    # under it (previously the FK SET NULL stranded the committed pivot).
    with pytest.raises(ValidationError, match="exploration pivots invalidate it"):
        api.delete_exploration_node(decision.node_id, actor=actor)
    assert api.get_exploration_node(pivot.node_id).invalidates_node_id == decision.node_id

    archived = api.update_exploration_node(
        pivot.node_id, status=ExplorationNodeStatus.ARCHIVED, actor=actor
    )
    assert archived.status == ExplorationNodeStatus.ARCHIVED


def test_status_only_commit_tolerates_legacy_stranded_invalidation_target():
    api, actor, project, question, _dataset, claim = _create_exploration_context()
    pivot = _create_pivot_node(
        api,
        project,
        question,
        actor,
        title="Pivot invalidating a claim",
        invalidates_claim_id=claim.claim_id,
    )
    with pytest.raises(ValidationError, match="exploration pivots invalidate it"):
        api.delete_claim(claim.claim_id, actor=actor)

    # Rows stranded before delete guards existed (FK SET NULL) must still be
    # able to make status-only transitions.
    _engine, session = api._test_resources  # type: ignore[attr-defined]
    session.execute(
        update(ExplorationNodeModel)
        .where(ExplorationNodeModel.node_id == str(pivot.node_id))
        .values(invalidates_claim_id=None)
    )
    session.commit()

    committed = api.update_exploration_node(
        pivot.node_id, status=ExplorationNodeStatus.COMMITTED, actor=actor
    )
    assert committed.status == ExplorationNodeStatus.COMMITTED
    assert committed.invalidates_claim_id is None


def test_staged_pivot_can_switch_invalidation_between_node_and_claim():
    api, actor, project, question, _dataset, claim = _create_exploration_context()
    decision = _create_decision_node(api, project, question, actor, title="Old path")
    pivot = _create_pivot_node(
        api,
        project,
        question,
        actor,
        title="Pivot that re-points",
        invalidates_node_id=decision.node_id,
    )

    switched = api.update_exploration_node(
        pivot.node_id, invalidates_claim_id=claim.claim_id, actor=actor
    )
    assert switched.invalidates_claim_id == claim.claim_id
    assert switched.invalidates_node_id is None

    switched_back = api.update_exploration_node(
        pivot.node_id, invalidates_node_id=decision.node_id, actor=actor
    )
    assert switched_back.invalidates_node_id == decision.node_id
    assert switched_back.invalidates_claim_id is None


@pytest.mark.parametrize(
    ("node_type", "field_kwargs", "match"),
    [
        (
            ExplorationNodeType.DECISION,
            {"alternatives_considered": ["Mixed model"], "rationale": "Structured."},
            "choice",
        ),
        (
            ExplorationNodeType.DECISION,
            {"choice": "Mixed model", "rationale": "Structured."},
            "alternatives_considered",
        ),
        (
            ExplorationNodeType.DECISION,
            {"choice": "Mixed model", "alternatives_considered": ["Bootstrap"]},
            "rationale",
        ),
        (
            ExplorationNodeType.DEAD_END,
            {"failure_mode": "Intervals stayed wide.", "lesson": "Model first."},
            "hypothesis",
        ),
        (
            ExplorationNodeType.DEAD_END,
            {"hypothesis": "Bootstrap would separate.", "lesson": "Model first."},
            "failure_mode",
        ),
        (
            ExplorationNodeType.DEAD_END,
            {
                "hypothesis": "Bootstrap would separate.",
                "failure_mode": "Intervals stayed wide.",
            },
            "lesson",
        ),
        (
            ExplorationNodeType.PIVOT,
            {"rationale": "The old path is stale.", "invalidates_node_id": "decision"},
            "trigger",
        ),
        (
            ExplorationNodeType.PIVOT,
            {"trigger": "New evidence.", "invalidates_node_id": "decision"},
            "rationale",
        ),
    ],
)
def test_exploration_nodes_require_type_specific_fields(
    node_type,
    field_kwargs,
    match,
):
    api, actor, project, question, _dataset, _claim = _create_exploration_context()
    decision = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Decision target for pivot tests",
    )
    if field_kwargs.get("invalidates_node_id") == "decision":
        field_kwargs = {**field_kwargs, "invalidates_node_id": decision.node_id}

    with pytest.raises(ValidationError, match=match):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=node_type,
            title=f"Missing {match}",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=question.question_id,
            ),
            actor=actor,
            **field_kwargs,
        )


def test_exploration_nodes_reject_committed_edits_and_cycles():
    api, actor, project, question, _dataset, _claim = _create_exploration_context()
    committed = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Committed decision",
    )
    api.update_exploration_node(
        committed.node_id,
        status=ExplorationNodeStatus.COMMITTED,
        actor=actor,
    )
    with pytest.raises(ValidationError, match="Only staged"):
        api.update_exploration_node(
            committed.node_id,
            title="Edited after commit",
            actor=actor,
        )

    self_loop = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Self-loop candidate",
    )
    with pytest.raises(ValidationError, match="depend on themselves"):
        api.update_exploration_node(
            self_loop.node_id,
            parent_node_ids=[self_loop.node_id],
            actor=actor,
        )

    direct_parent = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Direct parent",
    )
    direct_child = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Direct child",
    )
    api.update_exploration_node(
        direct_child.node_id,
        parent_node_ids=[direct_parent.node_id],
        actor=actor,
    )
    with pytest.raises(ValidationError, match="acyclic"):
        api.update_exploration_node(
            direct_parent.node_id,
            parent_node_ids=[direct_child.node_id],
            actor=actor,
        )

    first = _create_decision_node(api, project, question, actor, title="First")
    second = _create_decision_node(api, project, question, actor, title="Second")
    third = _create_decision_node(api, project, question, actor, title="Third")
    api.update_exploration_node(
        second.node_id,
        parent_node_ids=[first.node_id],
        actor=actor,
    )
    api.update_exploration_node(
        third.node_id,
        parent_node_ids=[second.node_id],
        actor=actor,
    )
    with pytest.raises(ValidationError, match="acyclic"):
        api.update_exploration_node(
            first.node_id,
            also_depends_on_node_ids=[third.node_id],
            actor=actor,
        )

    mixed_parent = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Mixed parent",
    )
    mixed_child = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Mixed child",
    )
    api.update_exploration_node(
        mixed_child.node_id,
        parent_node_ids=[mixed_parent.node_id],
        actor=actor,
    )
    with pytest.raises(ValidationError, match="acyclic"):
        api.update_exploration_node(
            mixed_parent.node_id,
            parent_node_ids=[mixed_child.node_id],
            also_depends_on_node_ids=[direct_child.node_id],
            actor=actor,
        )


def test_exploration_nodes_reject_cross_project_references():
    api, actor, project, question, _dataset, claim = _create_exploration_context()
    other_project = api.create_project("Other Exploration Project", actor=actor)
    other_question = api.create_question(
        project_id=other_project.project_id,
        text="Other project question?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    other_dataset = api.create_dataset(
        project_id=other_project.project_id,
        primary_question_id=other_question.question_id,
        actor=actor,
    )
    other_claim = api.create_claim(
        project_id=other_project.project_id,
        statement="Other project claim.",
        confidence=30,
        supported_by_dataset_ids=[other_dataset.dataset_id],
        actor=actor,
    )
    node = _create_decision_node(
        api,
        project,
        question,
        actor,
        title="Project-local decision",
    )
    other_node = api.create_exploration_node(
        project_id=other_project.project_id,
        node_type=ExplorationNodeType.DECISION,
        title="Other project decision",
        target=EntityRef(
            entity_type=EntityType.QUESTION,
            entity_id=other_question.question_id,
        ),
        choice="Other choice",
        alternatives_considered=["Other alternative"],
        rationale="This belongs elsewhere.",
        actor=actor,
    )

    with pytest.raises(ValidationError, match="target must belong"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.DECISION,
            title="Cross-project target",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=other_question.question_id,
            ),
            choice="Invalid",
            alternatives_considered=["Stay local"],
            rationale="Targets must stay local.",
            actor=actor,
        )

    with pytest.raises(ValidationError, match="evidence_refs must belong"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.DEAD_END,
            title="Cross-project evidence",
            target=EntityRef(entity_type=EntityType.CLAIM, entity_id=claim.claim_id),
            evidence_refs=[
                EntityRef(
                    entity_type=EntityType.QUESTION,
                    entity_id=other_question.question_id,
                )
            ],
            hypothesis="External evidence would explain this.",
            failure_mode="It belongs to another project.",
            lesson="Keep evidence refs project-local.",
            actor=actor,
        )

    with pytest.raises(ValidationError, match="edges must stay within"):
        api.update_exploration_node(
            node.node_id,
            parent_node_ids=[other_node.node_id],
            actor=actor,
        )

    with pytest.raises(ValidationError, match="Invalidated exploration nodes"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.PIVOT,
            title="Cross-project invalidated node",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=question.question_id,
            ),
            trigger="A cross-project node looks stale.",
            rationale="This must stay local.",
            invalidates_node_id=other_node.node_id,
            actor=actor,
        )

    with pytest.raises(ValidationError, match="Invalidated claims"):
        api.create_exploration_node(
            project_id=project.project_id,
            node_type=ExplorationNodeType.PIVOT,
            title="Cross-project invalidated claim",
            target=EntityRef(
                entity_type=EntityType.QUESTION,
                entity_id=question.question_id,
            ),
            trigger="A cross-project claim looks stale.",
            rationale="This must stay local.",
            invalidates_claim_id=other_claim.claim_id,
            actor=actor,
        )


def test_dataset_requires_primary_question():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Neuro Project", actor=actor)
    with pytest.raises(ValidationError):
        api.create_dataset(
            project_id=project.project_id,
            primary_question_id=None,  # type: ignore[arg-type]
            actor=actor,
        )


def test_commit_hash_is_content_addressed():
    api = repository_backed_api()
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can legacy duplicate external references keep their hash?",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    artifact = _external_artifact()
    files = [DatasetFile(path="data.csv", checksum="abc123")]
    metadata = {
        EXTERNAL_ARTIFACTS_METADATA_KEY: encode_external_artifacts([artifact, artifact])
    }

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
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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


def test_dataset_commit_requires_active_question():
    api = repository_backed_api()
    actor = _actor()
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


def _manifest_note_fixture():
    api = repository_backed_api()
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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


def test_analysis_accepts_external_run_reference_and_rejects_duplicates():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Analysis Run Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Can analysis runs be referenced externally?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        status=DatasetStatus.COMMITTED,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="sha256:data")]
        ),
        actor=actor,
    )
    run = ExternalArtifactReference(
        source_system="mlflow",
        uri="mlflow://experiments/fly/runs/run-001",
        content_hash="sha256:run001",
        metadata={"run_name": "gain-fit"},
    )

    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-1",
        code_version="git:abc123",
        external_artifacts=[run],
        actor=actor,
    )

    assert analysis.external_artifacts == [run]
    with pytest.raises(ValidationError, match="Duplicate external artifact reference"):
        api.update_analysis(
            analysis.analysis_id,
            external_artifacts=[run, run],
            actor=actor,
        )


def test_dataset_manifest_rejects_duplicate_external_artifact_reference():
    api = repository_backed_api()
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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


def test_question_status_superseded_is_terminal_and_active_to_staged_remains_disallowed():
    api = repository_backed_api()
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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


def test_session_creation_starts_active_without_end_time():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Neuro Project", actor=actor)

    session = api.create_session(
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        actor=actor,
    )

    assert session.status == SessionStatus.ACTIVE
    assert session.ended_at is None


def test_committed_dataset_is_immutable():
    api = repository_backed_api()
    actor = _actor()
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


def test_delete_question_rejects_primary_dataset_and_session_references():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Question delete guards", actor=actor)
    dataset_question = api.create_question(
        project_id=project.project_id,
        text="Primary dataset question",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    api.create_dataset(
        project_id=project.project_id,
        primary_question_id=dataset_question.question_id,
        actor=actor,
    )

    with pytest.raises(ValidationError, match="datasets use"):
        api.delete_question(dataset_question.question_id, actor=actor)

    session_question = api.create_question(
        project_id=project.project_id,
        text="Primary session question",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    api.create_session(
        project_id=project.project_id,
        session_type=SessionType.SCIENTIFIC,
        primary_question_id=session_question.question_id,
        actor=actor,
    )

    with pytest.raises(ValidationError, match="sessions use"):
        api.delete_question(session_question.question_id, actor=actor)


def test_delete_question_rejects_secondary_dataset_links():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Question secondary delete guards", actor=actor)
    primary_question = api.create_question(
        project_id=project.project_id,
        text="Primary committed dataset question",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    secondary_question = api.create_question(
        project_id=project.project_id,
        text="Secondary committed dataset question",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    api.create_dataset(
        project_id=project.project_id,
        primary_question_id=primary_question.question_id,
        secondary_question_ids=[secondary_question.question_id],
        status=DatasetStatus.COMMITTED,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        actor=actor,
    )

    with pytest.raises(ValidationError, match="datasets link"):
        api.delete_question(secondary_question.question_id, actor=actor)


def test_delete_question_rejects_claim_answer_links():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Question claim delete guards", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Question answered by a claim",
        question_type=QuestionType.DESCRIPTIVE,
        actor=actor,
    )
    api.create_claim(
        project_id=project.project_id,
        statement="This claim answers the question.",
        confidence=0.8,
        answers_question_ids=[question.question_id],
        actor=actor,
    )

    with pytest.raises(ValidationError, match="claims answer"):
        api.delete_question(question.question_id, actor=actor)


def test_delete_note_rejects_graph_draft_references():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Note delete graph guard", actor=actor)
    note = api.create_note(
        project_id=project.project_id,
        raw_content="Raw observation for graph review.",
        actor=actor,
    )
    api.graph_drafts.records.save_graph_change_set(
        GraphChangeSet(
            change_set_id=uuid4(),
            project_id=project.project_id,
            source_note_id=note.note_id,
            source_note_ids=[note.note_id],
            provider="test",
            model="test-model",
            prompt_version="test-prompt",
            status=GraphChangeSetStatus.COMMITTED,
        )
    )

    with pytest.raises(ValidationError, match="graph drafts reference"):
        api.delete_note(note.note_id, actor=actor)


def test_delete_dataset_rejects_committed_and_referenced_datasets():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Dataset delete guards", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Which datasets should remain durable?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    committed = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        status=DatasetStatus.COMMITTED,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        actor=actor,
    )
    with pytest.raises(ValidationError, match="Only staged"):
        api.delete_dataset(committed.dataset_id, actor=actor)

    analysis_dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[analysis_dataset.dataset_id],
        method_hash="method-1",
        code_version="v1",
        actor=actor,
    )
    with pytest.raises(ValidationError, match="analyses reference"):
        api.delete_dataset(analysis_dataset.dataset_id, actor=actor)

    claim_dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    api.create_claim(
        project_id=project.project_id,
        statement="This dataset is cited by a claim.",
        confidence=0.7,
        supported_by_dataset_ids=[claim_dataset.dataset_id],
        actor=actor,
    )
    with pytest.raises(ValidationError, match="claims reference"):
        api.delete_dataset(claim_dataset.dataset_id, actor=actor)


def test_promote_operational_session_to_dataset():
    api = repository_backed_api()
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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
    actor = _actor()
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


def test_archived_dataset_cannot_be_recommitted():
    api = repository_backed_api()
    actor = _actor()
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


def test_session_link_code_roundtrip():
    api = repository_backed_api()
    actor = _actor()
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


def test_auth_service_register_and_authenticate():
    service = AuthService()
    user = service.register_user("sam", "secret", Role.ADMIN)
    authenticated = service.authenticate("sam", "secret")
    assert authenticated.user_id == user.user_id


def test_role_required_for_writes():
    api = repository_backed_api()
    viewer = _actor(Role.VIEWER)
    with pytest.raises(AuthError):
        api.create_project("Nope", actor=viewer)


def test_scientific_session_requires_question():
    api = repository_backed_api()
    actor = _actor()
    project = api.create_project("Neuro Project", actor=actor)
    with pytest.raises(ValidationError):
        api.create_session(
            project_id=project.project_id,
            session_type=SessionType.SCIENTIFIC,
            actor=actor,
        )


def test_operational_session_disallows_primary_question():
    api = repository_backed_api()
    actor = _actor()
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


def test_question_refactor_records_entity_versions_for_every_changed_question():
    """L109: refactors must appear in /questions/{id}/versions like other edits."""

    api = repository_backed_api()
    actor = _actor()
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
    actor = _actor()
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
