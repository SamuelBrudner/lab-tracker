from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    EntityOrigin,
    EntityRef,
    EntityType,
    ExplorationNode,
    ExplorationNodeType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeSet,
    GraphDraftSemanticType,
    Note,
    NoteArchiveReason,
    Project,
    Question,
    QuestionType,
    utc_now,
)
from lab_tracker.services.graph_draft_applier import GraphPatchApplier
from tests.graph_drafts.record_helpers import (
    dead_end_fields,
    make_change_set,
    make_operation,
    resolve_prediction_op,
)


def test_graph_patch_applier_resolves_client_refs_before_create_service_call() -> None:
    project_id = uuid4()
    question_id = uuid4()
    captured: dict[str, Any] = {}

    class Notes:
        def create_note(
            self,
            *,
            project_id: UUID,
            raw_content: str,
            transcribed_text: str | None,
            targets: list[EntityRef],
            metadata: dict[str, str],
            status: Any,
            actor: Any,
            **_: Any,
        ) -> Note:
            captured.update(
                {
                    "project_id": project_id,
                    "raw_content": raw_content,
                    "targets": targets,
                    "status": status,
                    "actor": actor,
                }
            )
            return Note(
                note_id=uuid4(),
                project_id=project_id,
                raw_content=raw_content,
                targets=targets,
                metadata=metadata or {},
                status=status,
            )

    applier = GraphPatchApplier(
        projects=SimpleNamespace(),
        questions=SimpleNamespace(),
        notes=Notes(),
        sessions=SimpleNamespace(),
        datasets=SimpleNamespace(),
        analyses=SimpleNamespace(),
        claims=SimpleNamespace(),
        visualizations=SimpleNamespace(),
    )
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=uuid4(),
        sequence=1,
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.NOTE,
        semantic_type=GraphDraftSemanticType.CREATE_NOTE,
        payload={
            "project_id": str(project_id),
            "raw_content": "Resolved note",
            "targets": [
                {
                    "entity_type": "question",
                    "entity_id": {"$ref": "question-1"},
                }
            ],
        },
    )

    result = applier.apply_graph_operation(
        operation,
        ref_map={"question-1": question_id},
        actor=None,
        change_set=make_change_set(project_id),
    )

    assert result.raw_content == "Resolved note"
    assert captured["project_id"] == project_id
    assert captured["targets"] == [
        EntityRef(entity_type=EntityType.QUESTION, entity_id=question_id)
    ]
    assert captured["actor"] is None


def test_graph_patch_applier_preserves_update_field_presence_and_explicit_null() -> None:
    project_id = uuid4()
    question_id = uuid4()
    captured: dict[str, Any] = {}

    class Questions:
        def update_question(self, entity_id: UUID, **kwargs: Any) -> Project:
            captured["entity_id"] = entity_id
            captured["kwargs"] = kwargs
            return Project(project_id=project_id, name="Placeholder")

    applier = GraphPatchApplier(
        projects=SimpleNamespace(),
        questions=Questions(),
        notes=SimpleNamespace(),
        sessions=SimpleNamespace(),
        datasets=SimpleNamespace(),
        analyses=SimpleNamespace(),
        claims=SimpleNamespace(),
        visualizations=SimpleNamespace(),
    )
    change_set = make_change_set(project_id)
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=change_set.change_set_id,
        sequence=1,
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.QUESTION,
        semantic_type=GraphDraftSemanticType.UPDATE_ENTITY,
        target_entity_id=question_id,
        payload={"hypothesis": None},
        rationale="Clear only the hypothesis.",
    )

    applier.apply_graph_operation(
        operation,
        ref_map={},
        actor=None,
        change_set=change_set,
    )

    assert captured["entity_id"] == question_id
    assert captured["kwargs"]["hypothesis"] is None
    assert "text" not in captured["kwargs"]
    assert "status" not in captured["kwargs"]


def test_graph_patch_applier_forwards_nullable_project_group_id() -> None:
    project_id = uuid4()
    captured: dict[str, Any] = {}

    class Projects:
        def update_project(self, entity_id: UUID, **kwargs: Any) -> Project:
            captured.update({"entity_id": entity_id, **kwargs})
            return Project(project_id=entity_id, name="Project")

    applier = GraphPatchApplier(
        projects=Projects(),
        questions=SimpleNamespace(),
        notes=SimpleNamespace(),
        sessions=SimpleNamespace(),
        datasets=SimpleNamespace(),
        analyses=SimpleNamespace(),
        claims=SimpleNamespace(),
        visualizations=SimpleNamespace(),
    )
    change_set = make_change_set(project_id)
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=change_set.change_set_id,
        sequence=1,
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.PROJECT,
        semantic_type=GraphDraftSemanticType.UPDATE_ENTITY,
        target_entity_id=project_id,
        payload={"group_id": None},
        rationale="Detach from the group.",
    )

    applier.apply_graph_operation(
        operation,
        ref_map={},
        actor=None,
        change_set=change_set,
    )

    assert captured["entity_id"] == project_id
    assert captured["group_id"] is None
    assert "name" not in captured


def test_graph_patch_applier_forwards_resolve_prediction_to_claim_update() -> None:
    change_set = make_change_set(uuid4())
    claim_id, dataset_id = uuid4(), uuid4()
    captured: dict[str, Any] = {}

    def update_claim(target_id: UUID, **kwargs: Any) -> Any:
        captured.update({"claim_id": target_id, **kwargs})
        return SimpleNamespace(claim_id=target_id)

    applier = _exploration_applier({}, claims=SimpleNamespace(update_claim=update_claim))
    operation = resolve_prediction_op(
        {
            "status": "supported",
            "supported_by_dataset_ids": [str(dataset_id)],
            "terminal_reason": None,
        },
        target_entity_id=claim_id,
    )

    result = applier.apply_graph_operation(operation, ref_map={}, actor=None, change_set=change_set)

    assert result.claim_id == claim_id
    assert captured["claim_id"] == claim_id
    assert captured["status"].value == "supported"
    assert captured["supported_by_dataset_ids"] == [dataset_id]
    assert captured["terminal_reason"] is None
    assert captured["change_set_id"] == change_set.change_set_id
    assert captured["origin"] == EntityOrigin.AI_SUGGESTED


def _exploration_applier(captured: dict[str, Any], **overrides: Any) -> GraphPatchApplier:
    def create_exploration_node(project_id: UUID, **kwargs: Any) -> ExplorationNode:
        captured.update({"project_id": project_id, **kwargs})
        return ExplorationNode(
            node_id=uuid4(),
            project_id=project_id,
            node_type=kwargs["node_type"],
            title=kwargs["title"],
            target=kwargs["target"],
            hypothesis=kwargs.get("hypothesis"),
            failure_mode=kwargs.get("failure_mode"),
            lesson=kwargs.get("lesson"),
            origin=kwargs["origin"],
            change_set_id=kwargs["change_set_id"],
        )

    services: dict[str, Any] = {
        name: SimpleNamespace()
        for name in (
            "projects",
            "questions",
            "notes",
            "sessions",
            "datasets",
            "analyses",
            "claims",
            "visualizations",
        )
    }
    services["exploration"] = SimpleNamespace(create_exploration_node=create_exploration_node)
    services.update(overrides)
    return GraphPatchApplier(**services)


def _record_dead_end_operation(
    change_set: GraphChangeSet,
    *,
    error_metadata: dict[str, Any] | None = None,
) -> GraphChangeOperation:
    return GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=change_set.change_set_id,
        sequence=1,
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_DEAD_END,
        payload={
            "project_id": str(change_set.project_id),
            "node_type": "dead_end",
            "title": "Bootstrap path underpowered",
            "target": {"entity_type": "question", "entity_id": {"$ref": "q1"}},
            **dead_end_fields(),
        },
        error_metadata=error_metadata or {},
    )


def test_graph_patch_applier_creates_exploration_node_with_origin_and_change_set_backlink() -> None:
    change_set = make_change_set(uuid4())
    question_id = uuid4()
    captured: dict[str, Any] = {}
    applier = _exploration_applier(captured)

    result = applier.apply_graph_operation(
        _record_dead_end_operation(change_set),
        ref_map={"q1": question_id},
        actor=None,
        change_set=change_set,
    )

    assert isinstance(result, ExplorationNode)
    assert result.node_type == ExplorationNodeType.DEAD_END
    assert captured["project_id"] == change_set.project_id
    assert captured["target"] == EntityRef(entity_type=EntityType.QUESTION, entity_id=question_id)
    assert captured["origin"] == EntityOrigin.AI_SUGGESTED
    assert captured["change_set_id"] == change_set.change_set_id
    assert captured["origin_prompt_version"] == change_set.prompt_version
    assert captured["origin_model"] == change_set.model
    assert captured["lesson"] == "Paired designs need a paired test."


def test_graph_patch_applier_stamps_user_revised_on_edited_exploration_node() -> None:
    change_set = make_change_set(uuid4())
    captured: dict[str, Any] = {}
    applier = _exploration_applier(captured)

    applier.apply_graph_operation(
        _record_dead_end_operation(change_set, error_metadata={"edited_at": utc_now().isoformat()}),
        ref_map={"q1": uuid4()},
        actor=None,
        change_set=change_set,
    )

    assert captured["origin"] == EntityOrigin.USER_REVISED


def test_graph_patch_applier_rejects_exploration_node_without_service() -> None:
    change_set = make_change_set(uuid4())
    applier = _exploration_applier({}, exploration=None)

    with pytest.raises(ValidationError, match="Exploration service is not configured."):
        applier.apply_graph_operation(
            _record_dead_end_operation(change_set),
            ref_map={"q1": uuid4()},
            actor=None,
            change_set=change_set,
        )


def test_graph_patch_applier_merge_questions_calls_refactor_with_reason_and_origin() -> None:
    change_set = make_change_set(uuid4())
    source_id = uuid4()
    captured: dict[str, Any] = {}
    replacement = Question(
        question_id=uuid4(),
        project_id=change_set.project_id,
        text="Which contrast is testable this week?",
        question_type=QuestionType.HYPOTHESIS_DRIVEN,
    )

    def refactor_question(question_id: UUID, **kwargs: Any) -> Any:
        captured.update({"question_id": question_id, **kwargs})
        return SimpleNamespace(replacement_question=replacement)

    applier = _exploration_applier(
        {}, questions=SimpleNamespace(refactor_question=refactor_question)
    )
    operation = make_operation(
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.QUESTION,
        semantic_type=GraphDraftSemanticType.MERGE_QUESTIONS,
        payload={
            "replacement": {
                "text": replacement.text,
                "question_type": "hypothesis_driven",
                "status": "active",
            },
            "reason": "Two captures ask the same question.",
        },
        target_entity_id=source_id,
    )

    result = applier.apply_graph_operation(operation, ref_map={}, actor=None, change_set=change_set)

    assert result is replacement
    assert captured["question_id"] == source_id
    assert captured["replacement_text"] == replacement.text
    assert captured["replacement_status"].value == "active"
    assert captured["reason"] == "Two captures ask the same question."
    assert captured["origin"] == EntityOrigin.AI_SUGGESTED
    assert captured["change_set_id"] == change_set.change_set_id
    assert captured["origin_prompt_version"] == change_set.prompt_version


def test_graph_patch_applier_retire_note_calls_archive_note_with_reason() -> None:
    change_set = make_change_set(uuid4())
    note_id = uuid4()
    captured: dict[str, Any] = {}

    def archive_note(target_id: UUID, *, reason: NoteArchiveReason, actor: Any) -> Note:
        captured.update({"note_id": target_id, "reason": reason, "actor": actor})
        return Note(note_id=target_id, project_id=change_set.project_id, raw_content="old")

    applier = _exploration_applier({}, notes=SimpleNamespace(archive_note=archive_note))

    def retire(reason: str) -> GraphChangeOperation:
        return make_operation(
            op=GraphChangeOp.UPDATE,
            entity_type=EntityType.NOTE,
            semantic_type=GraphDraftSemanticType.RETIRE_NOTE,
            payload={"reason": reason},
            target_entity_id=note_id,
        )

    result = applier.apply_graph_operation(
        retire("superseded"), ref_map={}, actor=None, change_set=change_set
    )
    assert result.note_id == note_id
    assert captured["reason"] == NoteArchiveReason.SUPERSEDED

    with pytest.raises(ValidationError, match="superseded or reviewed_not_relevant"):
        applier.apply_graph_operation(
            retire("archived_unreviewed"), ref_map={}, actor=None, change_set=change_set
        )
