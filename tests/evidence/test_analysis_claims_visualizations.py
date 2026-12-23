from uuid import uuid4

import pytest

from lab_tracker.api import LabTrackerAPI
from lab_tracker.auth import AuthContext, Role
from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    AnalysisStatus,
    ClaimInput,
    ClaimRelation,
    ClaimStatus,
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    EntityOrigin,
    EntityType,
    ExternalArtifactReference,
    QuestionStatus,
    QuestionType,
    VisualizationInput,
)
from tests.support.api import repository_backed_api


def _actor(role: Role = Role.ADMIN) -> AuthContext:
    return AuthContext(user_id=uuid4(), role=role)


def _setup_project_with_question(api: LabTrackerAPI, actor: AuthContext):
    project = api.create_project("Neuro Project", actor=actor)
    question = api.create_question(
        project_id=project.project_id,
        text="Is the signal stable?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    return project, question


def test_analysis_commit_requires_committed_datasets():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-1",
        code_version="v1",
        actor=actor,
    )
    with pytest.raises(ValidationError):
        api.commit_analysis(analysis.analysis_id, actor=actor)
    api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
    analysis_result, claims, visualizations = api.commit_analysis(
        analysis.analysis_id,
        environment_hash="env-1",
        claims=[
            ClaimInput(
                statement="Signal is stable",
                confidence=0.8,
                status=ClaimStatus.SUPPORTED,
                answers_question_ids=[question.question_id],
            )
        ],
        visualizations=[
            VisualizationInput(
                viz_type="line",
                file_path="figs/signal.png",
            )
        ],
        actor=actor,
    )
    assert analysis_result.status == AnalysisStatus.COMMITTED
    assert analysis_result.environment_hash == "env-1"
    assert claims and analysis.analysis_id in claims[0].supported_by_analysis_ids
    assert claims[0].answers_question_ids == [question.question_id]
    assert visualizations


def test_archived_committed_analysis_remains_immutable():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        status=DatasetStatus.COMMITTED,
        actor=actor,
    )
    run = ExternalArtifactReference(
        source_system="wandb",
        uri="https://wandb.ai/lab/run-1",
        content_hash="sha256:run001",
        metadata={"run_name": "signal-fit"},
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-1",
        code_version="v1",
        status=AnalysisStatus.COMMITTED,
        environment_hash="env-1",
        external_artifacts=[run],
        actor=actor,
    )
    archived = api.update_analysis(
        analysis.analysis_id,
        status=AnalysisStatus.ARCHIVED,
        terminal_reason="Superseded by a corrected pipeline.",
        actor=actor,
    )
    assert archived.status == AnalysisStatus.ARCHIVED

    with pytest.raises(ValidationError, match="Committed analyses are immutable"):
        api.update_analysis(
            analysis.analysis_id,
            environment_hash="env-2",
            actor=actor,
        )
    with pytest.raises(ValidationError, match="Committed analyses are immutable"):
        api.update_analysis(
            analysis.analysis_id,
            external_artifacts=[],
            actor=actor,
        )

    reloaded = api.get_analysis(analysis.analysis_id)
    assert reloaded.environment_hash == "env-1"
    assert reloaded.external_artifacts == [run]


def test_analysis_cannot_be_created_as_committed_with_staged_datasets():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )

    with pytest.raises(ValidationError):
        api.create_analysis(
            project_id=project.project_id,
            dataset_ids=[dataset.dataset_id],
            method_hash="method-1",
            code_version="v1",
            status=AnalysisStatus.COMMITTED,
            actor=actor,
        )

    api.update_dataset(
        dataset.dataset_id,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        actor=actor,
    )
    api.update_dataset(dataset.dataset_id, status=DatasetStatus.COMMITTED, actor=actor)
    committed = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-2",
        code_version="v2",
        status=AnalysisStatus.COMMITTED,
        actor=actor,
    )

    assert committed.status == AnalysisStatus.COMMITTED


def test_claim_status_transitions_and_edits():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Baseline distribution is stable",
        confidence=45.0,
        actor=actor,
    )
    with pytest.raises(ValidationError):
        api.update_claim(claim.claim_id, status=ClaimStatus.SUPPORTED, actor=actor)
    supported = api.update_claim(
        claim.claim_id,
        status=ClaimStatus.SUPPORTED,
        supported_by_dataset_ids=[dataset.dataset_id],
        actor=actor,
    )
    assert supported.status == ClaimStatus.SUPPORTED
    with pytest.raises(ValidationError):
        api.update_claim(claim.claim_id, statement="Updated statement", actor=actor)


def test_update_claim_can_clear_support_links_with_empty_lists():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-1",
        code_version="v1",
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Linked evidence can be revised before support review.",
        confidence=45.0,
        supported_by_dataset_ids=[dataset.dataset_id],
        supported_by_analysis_ids=[analysis.analysis_id],
        actor=actor,
    )

    cleared_dataset = api.update_claim(
        claim.claim_id,
        supported_by_dataset_ids=[],
        actor=actor,
    )
    assert cleared_dataset.supported_by_dataset_ids == []
    assert cleared_dataset.supported_by_analysis_ids == [analysis.analysis_id]

    cleared_analysis = api.update_claim(
        claim.claim_id,
        supported_by_analysis_ids=[],
        actor=actor,
    )
    assert cleared_analysis.supported_by_dataset_ids == []
    assert cleared_analysis.supported_by_analysis_ids == []


def test_claim_answers_question_links_round_trip_and_project_scope():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Baseline distribution is stable",
        confidence=45.0,
        answers_question_ids=[question.question_id],
        actor=actor,
    )
    assert claim.answers_question_ids == [question.question_id]
    assert api.get_claim(claim.claim_id).answers_question_ids == [question.question_id]

    _, foreign_question = _setup_project_with_question(api, actor)
    with pytest.raises(ValidationError):
        api.create_claim(
            project_id=project.project_id,
            statement="Answers a question from another project",
            confidence=10.0,
            answers_question_ids=[foreign_question.question_id],
            actor=actor,
        )


def test_claim_edges_and_external_citations_round_trip_with_cycle_guard():
    api = repository_backed_api()
    actor = _actor()
    project, _ = _setup_project_with_question(api, actor)
    citation = ExternalArtifactReference(
        source_system="doi",
        uri="doi:10.1101/example-preprint",
        content_hash="sha256:paper",
    )
    source = api.create_claim(
        project_id=project.project_id,
        statement="Perturbation reduces activity.",
        confidence=80.0,
        external_citations=[citation],
        actor=actor,
    )
    target = api.create_claim(
        project_id=project.project_id,
        statement="Perturbation does not affect activity.",
        confidence=25.0,
        actor=actor,
    )

    assert api.get_claim(source.claim_id).external_citations == [citation]
    edge = api.create_claim_edge(
        source.claim_id,
        target_claim_id=target.claim_id,
        relation=ClaimRelation.REFUTES,
        actor=actor,
    )

    assert edge.claim_id == source.claim_id
    assert edge.target_claim_id == target.claim_id
    assert edge.relation == ClaimRelation.REFUTES
    assert api.list_claim_edges(claim_id=source.claim_id) == [edge]
    with pytest.raises(ValidationError, match="Duplicate claim edge"):
        api.create_claim_edge(
            source.claim_id,
            target_claim_id=target.claim_id,
            relation=ClaimRelation.REFUTES,
            actor=actor,
        )
    with pytest.raises(ValidationError, match="cannot target the source"):
        api.create_claim_edge(
            source.claim_id,
            target_claim_id=source.claim_id,
            relation=ClaimRelation.EXTENDS,
            actor=actor,
        )
    with pytest.raises(ValidationError, match="would create a cycle"):
        api.create_claim_edge(
            target.claim_id,
            target_claim_id=source.claim_id,
            relation=ClaimRelation.DEPENDS_ON,
            actor=actor,
        )


def test_claim_external_citations_validate_iris_on_write():
    api = repository_backed_api()
    actor = _actor()
    project, _ = _setup_project_with_question(api, actor)
    with pytest.raises(ValidationError, match="well-formed IRI"):
        api.create_claim(
            project_id=project.project_id,
            statement="Invalid citation URI.",
            confidence=10.0,
            external_citations=[
                ExternalArtifactReference(
                    source_system="doi",
                    uri="not-a-doi",
                    content_hash="sha256:paper",
                )
            ],
            actor=actor,
        )


def test_visualization_filters_and_analysis_question_links():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-2",
        code_version="v2",
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Event rate increases",
        confidence=0.6,
        supported_by_analysis_ids=[analysis.analysis_id],
        actor=actor,
    )
    visualization = api.create_visualization(
        analysis_id=analysis.analysis_id,
        viz_type="heatmap",
        file_path="figs/heatmap.png",
        related_claim_ids=[claim.claim_id],
        actor=actor,
    )
    assert visualization.dataset_ids == [dataset.dataset_id]
    assert api.get_visualization(visualization.viz_id).dataset_ids == [dataset.dataset_id]
    by_claim = api.list_visualizations(claim_id=claim.claim_id)
    assert any(viz.viz_id == visualization.viz_id for viz in by_claim)
    assert [viz.dataset_ids for viz in by_claim] == [[dataset.dataset_id]]
    by_analysis = api.list_visualizations(analysis_id=analysis.analysis_id)
    assert any(viz.viz_id == visualization.viz_id for viz in by_analysis)
    by_question = api.list_analyses(question_id=question.question_id)
    assert any(item.analysis_id == analysis.analysis_id for item in by_question)


def test_delete_analysis_rejects_last_support_for_non_proposed_claim():
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        status=DatasetStatus.COMMITTED,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-guard",
        code_version="v1",
        status=AnalysisStatus.COMMITTED,
        actor=actor,
    )
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Analysis supports the conclusion.",
        confidence=0.9,
        status=ClaimStatus.SUPPORTED,
        supported_by_analysis_ids=[analysis.analysis_id],
        actor=actor,
    )

    with pytest.raises(ValidationError, match="last support link"):
        api.delete_analysis(analysis.analysis_id, actor=actor)
    assert api.get_claim(claim.claim_id).supported_by_analysis_ids == [analysis.analysis_id]
    assert (
        len(api.list_entity_versions(entity_type=EntityType.CLAIM, entity_id=claim.claim_id)) == 1
    )


@pytest.mark.parametrize(
    "status", [ClaimStatus.PROPOSED, ClaimStatus.REJECTED, ClaimStatus.SUPPORTED]
)
def test_delete_analysis_records_support_change_in_claim_history(status: ClaimStatus):
    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        status=DatasetStatus.COMMITTED,
        commit_manifest=DatasetCommitManifestInput(
            files=[DatasetFile(path="data.csv", checksum="abc123")]
        ),
        actor=actor,
    )
    analysis = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[dataset.dataset_id],
        method_hash="method-rejected",
        code_version="v1",
        status=AnalysisStatus.COMMITTED,
        actor=actor,
    )
    remaining = [dataset.dataset_id] if status == ClaimStatus.SUPPORTED else []
    claim = api.create_claim(
        project_id=project.project_id,
        statement="Claim with linked evidence.",
        confidence=0.9,
        status=status,
        terminal_reason="Follow-up review rejected this."
        if status == ClaimStatus.REJECTED
        else None,
        supported_by_dataset_ids=remaining,
        supported_by_analysis_ids=[analysis.analysis_id],
        actor=actor,
    )

    editor = _actor()
    deleted = api.delete_analysis(analysis.analysis_id, actor=editor)

    assert deleted.analysis_id == analysis.analysis_id
    current = api.get_claim(claim.claim_id)
    assert current.supported_by_analysis_ids == []
    assert current.supported_by_dataset_ids == remaining
    assert current.status == status
    versions = api.list_entity_versions(entity_type=EntityType.CLAIM, entity_id=claim.claim_id)
    assert [version.snapshot["supported_by_analysis_ids"] for version in versions] == [
        [str(analysis.analysis_id)],
        [],
    ]
    assert versions[-1].snapshot == current.model_dump(mode="json")
    assert versions[-1].created_by == str(editor.user_id)


def test_list_analyses_by_question_uses_the_repository_filter_without_loading_datasets(
    monkeypatch: pytest.MonkeyPatch,
):
    """L97: the repository already joins dataset question links for question_id."""

    api = repository_backed_api()
    actor = _actor()
    project, question = _setup_project_with_question(api, actor)
    other_question = api.create_question(
        project_id=project.project_id,
        text="Is the other signal stable?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        actor=actor,
    )
    linked_dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=question.question_id,
        actor=actor,
    )
    other_dataset = api.create_dataset(
        project_id=project.project_id,
        primary_question_id=other_question.question_id,
        actor=actor,
    )
    linked = api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[linked_dataset.dataset_id],
        method_hash="method-linked",
        code_version="v1",
        actor=actor,
    )
    api.create_analysis(
        project_id=project.project_id,
        dataset_ids=[other_dataset.dataset_id],
        method_hash="method-other",
        code_version="v1",
        actor=actor,
    )

    def no_dataset_scan(*_args, **_kwargs):
        raise AssertionError("list_analyses must not load every dataset")

    monkeypatch.setattr(api.analyses.datasets, "list_datasets", no_dataset_scan)

    by_question = api.list_analyses(question_id=question.question_id)

    assert [item.analysis_id for item in by_question] == [linked.analysis_id]


def test_delete_claim_edge_removes_edge_and_requires_source_claim_match():
    from lab_tracker.errors import NotFoundError, OpaqueTargetNotFoundError

    api = repository_backed_api()
    actor = _actor()
    project, _ = _setup_project_with_question(api, actor)
    a = api.create_claim(project.project_id, "A", 50.0, actor=actor)
    b = api.create_claim(project.project_id, "B", 50.0, actor=actor)
    edge = api.create_claim_edge(
        a.claim_id, target_claim_id=b.claim_id, relation=ClaimRelation.EXTENDS, actor=actor
    )

    with pytest.raises(OpaqueTargetNotFoundError, match="Claim edge does not exist"):
        api.delete_claim_edge(b.claim_id, edge.edge_id, actor=actor)
    assert api.list_claim_edges(claim_id=a.claim_id) == [edge]

    assert api.delete_claim_edge(a.claim_id, edge.edge_id, actor=actor) == edge
    assert api.list_claim_edges(claim_id=a.claim_id) == []
    assert api.list_claim_edges(project_id=project.project_id) == []
    with pytest.raises(NotFoundError, match="Claim edge does not exist"):
        api.delete_claim_edge(a.claim_id, edge.edge_id, actor=actor)


def test_delete_claim_edge_requires_contributor():
    from lab_tracker.errors import PermissionDeniedError

    api = repository_backed_api()
    actor = _actor()
    project, _ = _setup_project_with_question(api, actor)
    a = api.create_claim(project.project_id, "A", 50.0, actor=actor)
    b = api.create_claim(project.project_id, "B", 50.0, actor=actor)
    edge = api.create_claim_edge(
        a.claim_id, target_claim_id=b.claim_id, relation=ClaimRelation.EXTENDS, actor=actor
    )

    with pytest.raises(PermissionDeniedError):
        api.delete_claim_edge(a.claim_id, edge.edge_id, actor=_actor(Role.VIEWER))
    assert api.list_claim_edges(claim_id=a.claim_id) == [edge]


def test_interpret_claims_reads_edges_and_committed_pivots():
    from lab_tracker.models import (
        EntityRef,
        EntityType,
        ExplorationNodeStatus,
        ExplorationNodeType,
    )

    api = repository_backed_api()
    actor = _actor()
    project, _ = _setup_project_with_question(api, actor)
    a, b, c, d = (
        api.create_claim(project.project_id, statement, 50.0, actor=actor)
        for statement in ("A supersedes B", "B", "C refutes B", "D invalidated by pivot")
    )
    api.create_claim_edge(
        a.claim_id, target_claim_id=b.claim_id, relation=ClaimRelation.SUPERSEDES, actor=actor
    )
    api.create_claim_edge(
        c.claim_id, target_claim_id=b.claim_id, relation=ClaimRelation.REFUTES, actor=actor
    )
    node = api.create_exploration_node(
        project.project_id,
        node_type=ExplorationNodeType.PIVOT,
        title="Drop D",
        target=EntityRef(entity_type=EntityType.CLAIM, entity_id=d.claim_id),
        status=ExplorationNodeStatus.COMMITTED,
        trigger="The replication failed.",
        rationale="The effect vanished.",
        invalidates_claim_id=d.claim_id,
        actor=actor,
    )

    reads = {read.claim_id: read for read in api.interpret_claims([a, b, c, d])}

    assert [read.claim_id for read in api.interpret_claims([d, a])] == [d.claim_id, a.claim_id]
    assert reads[b.claim_id].effective_status.value == "superseded"
    assert reads[b.claim_id].superseded_by_claim_id == a.claim_id
    assert reads[b.claim_id].contested_by_claim_ids == [c.claim_id]
    assert reads[d.claim_id].effective_status.value == "invalidated"
    assert reads[d.claim_id].invalidated_by_node_id == node.node_id
    for claim in (a, c):
        assert reads[claim.claim_id].effective_status.value == claim.status.value
        assert reads[claim.claim_id].superseded_by_claim_id is None
        assert reads[claim.claim_id].contested_by_claim_ids == []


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
