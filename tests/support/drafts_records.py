"""Domain records and context services for graph draft component tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from lab_tracker.errors import NotFoundError
from lab_tracker.models import (
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeSet,
    GraphDraftSemanticType,
)
from lab_tracker.services.graph_draft_context import (
    GraphContextBuilder,
)


def make_change_set(
    project_id: UUID,
    *,
    source_note_ids: list[UUID] | None = None,
) -> GraphChangeSet:
    source_ids = list(source_note_ids or [])
    return GraphChangeSet(
        change_set_id=uuid4(),
        project_id=project_id,
        source_note_id=source_ids[0] if source_ids else uuid4(),
        source_note_ids=source_ids,
        model="fake-gpt",
        prompt_version="test",
    )


def make_operation(
    *,
    op: GraphChangeOp,
    entity_type: EntityType,
    semantic_type: GraphDraftSemanticType | None,
    payload: dict[str, Any],
    target_entity_id: UUID | None = None,
) -> GraphChangeOperation:
    return GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=uuid4(),
        sequence=1,
        op=op,
        entity_type=entity_type,
        semantic_type=semantic_type,
        payload=payload,
        target_entity_id=target_entity_id,
    )


def dead_end_fields() -> dict[str, Any]:
    return {
        "hypothesis": "Bootstrap intervals would separate the groups.",
        "failure_mode": "Intervals overlapped at every sample size.",
        "lesson": "Paired designs need a paired test.",
    }


def resolve_prediction_op(payload: dict[str, Any], **overrides: Any) -> GraphChangeOperation:
    return make_operation(
        op=overrides.get("op", GraphChangeOp.UPDATE),
        entity_type=overrides.get("entity_type", EntityType.CLAIM),
        semantic_type=GraphDraftSemanticType.RESOLVE_PREDICTION,
        payload=payload,
        target_entity_id=overrides.get("target_entity_id", uuid4()),
    )


_ENTITY_GETTERS = {
    "projects": "get_project",
    "questions": "get_question",
    "notes": "get_note",
    "sessions": "get_session",
    "datasets": "get_dataset",
    "analyses": "get_analysis",
    "claims": "get_claim",
    "visualizations": "get_visualization",
}


def _missing_entity(entity_id: UUID) -> Any:
    raise NotFoundError(f"{entity_id} does not exist.")


def stub_builder(**overrides: Any) -> GraphContextBuilder:
    services: dict[str, Any] = {
        name: SimpleNamespace(**{getter: _missing_entity})
        for name, getter in _ENTITY_GETTERS.items()
    }
    services.update(overrides)
    return GraphContextBuilder(**services)
