import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from lab_tracker.db_models import ExplorationNodeModel
from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    EntityRef,
    EntityType,
    ExplorationNodeStatus,
    ExplorationNodeType,
    QuestionType,
)
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


def test_dead_end_keeps_the_updated_tool_version_after_editing_the_lesson(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    client.headers.update(admin_auth_headers)
    project = client.post("/projects", json={"name": "Failed run"})
    assert project.status_code == 201, project.text
    project_id = project.json()["data"]["project_id"]
    question = client.post(
        "/questions",
        json={"project_id": project_id, "text": "Can we rerun it?", "question_type": "descriptive"},
    )
    assert question.status_code == 201, question.text
    created = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "target": {
                "entity_type": "question",
                "entity_id": question.json()["data"]["question_id"],
            },
            "node_type": "dead_end",
            "title": "Import failed",
            "hypothesis": "The reader accepts this file",
            "failure_mode": "Unsupported format",
            "lesson": "Convert the file",
            "tooling_context": "Reader 3 on Linux",
        },
    )
    assert created.status_code == 201, created.text
    path = "/exploration-nodes/" + created.json()["data"]["node_id"]

    def reopen() -> dict:
        response = client.get(path)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    assert reopen()["tooling_context"] == "Reader 3 on Linux"
    corrected = client.patch(path, json={"tooling_context": "Reader 3.1 on Linux"})
    assert corrected.status_code == 200, corrected.text
    assert reopen()["tooling_context"] == "Reader 3.1 on Linux"
    revised = client.patch(path, json={"lesson": "Upgrade the reader first"})
    assert revised.status_code == 200, revised.text
    saved = reopen()
    assert saved["lesson"] == "Upgrade the reader first"
    assert saved["tooling_context"] == "Reader 3.1 on Linux"


def test_exploration_nodes_preserve_decisions_dead_ends_and_pivots():
    api = repository_backed_api()
    actor = make_actor()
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
    actor = make_actor()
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
    api.update_exploration_node(pivot.node_id, status=ExplorationNodeStatus.COMMITTED, actor=actor)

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
