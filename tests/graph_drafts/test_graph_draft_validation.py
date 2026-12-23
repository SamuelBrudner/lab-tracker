from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from lab_tracker.errors import NotFoundError, ValidationError
from lab_tracker.graph_drafting import (
    GraphDraftingError,
    _batch_instructions,
)
from lab_tracker.models import (
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphDraftSemanticType,
    Project,
)
from lab_tracker.services.graph_draft_validation import (
    _SEMANTIC_ALLOWED_TARGETS,
    GraphPatchValidator,
)
from tests.graph_drafts.record_helpers import (
    dead_end_fields,
    make_change_set,
    make_operation,
    resolve_prediction_op,
)


def _patch_operation(
    *,
    project_id: UUID,
    entity_type: str = "question",
    semantic_type: str = "suggest_new_question",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "client_ref": "ref-1",
        "op": "create",
        "entity_type": entity_type,
        "semantic_type": semantic_type,
        "target_entity_id": None,
        "payload_json": json.dumps(
            payload
            or {
                "project_id": str(project_id),
                "text": "Does the extracted graph draft stay valid?",
                "question_type": "descriptive",
                "status": "staged",
            }
        ),
        "rationale": "Exercise the extracted validator.",
        "confidence": 0.8,
        "source_refs": [],
    }


def test_graph_patch_validator_parses_operations_and_checks_payload_references() -> None:
    project_id = uuid4()
    seen_refs: list[tuple[EntityType, UUID]] = []

    def get_entity(entity_type: EntityType, entity_id: UUID) -> Project:
        seen_refs.append((entity_type, entity_id))
        return Project(project_id=entity_id, name="Project")

    validator = GraphPatchValidator(get_graph_entity=get_entity)
    graph_patch = {
        "summary": "valid",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [_patch_operation(project_id=project_id)],
    }

    change_set = make_change_set(project_id)
    operations = validator.operations_from_graph_patch(change_set, graph_patch)

    assert operations[0].entity_type == EntityType.QUESTION
    assert operations[0].semantic_type == GraphDraftSemanticType.SUGGEST_NEW_QUESTION
    assert operations[0].source_refs[0]["source_note_ids"] == [str(change_set.source_note_id)]
    assert operations[0].source_refs[0]["source_note_ids_resolution"] == "single_source_fallback"
    assert seen_refs == [(EntityType.PROJECT, project_id)]


@pytest.mark.parametrize("content_field", ["text", "content", "body"])
def test_graph_patch_validator_normalizes_note_content_aliases(
    content_field: str,
) -> None:
    project_id = uuid4()
    operation = _patch_operation(
        project_id=project_id,
        entity_type="note",
        semantic_type="create_note",
        payload={
            "project_id": str(project_id),
            content_field: "Canonical note body",
        },
    )
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id,
            name="Project",
        )
    )

    operations = validator.operations_from_graph_patch(
        make_change_set(project_id),
        {
            "summary": "valid",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [operation],
        },
    )

    assert operations[0].payload == {
        "project_id": str(project_id),
        "raw_content": "Canonical note body",
    }


def test_graph_patch_validator_preserves_note_title_as_metadata() -> None:
    project_id = uuid4()
    operation = _patch_operation(
        project_id=project_id,
        entity_type="note",
        semantic_type="create_note",
        payload={
            "project_id": str(project_id),
            "raw_content": "Canonical note body",
            "title": "Human-facing label",
            "metadata": {"source": "batch"},
        },
    )
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id,
            name="Project",
        )
    )

    operations = validator.operations_from_graph_patch(
        make_change_set(project_id),
        {
            "summary": "valid",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [operation],
        },
    )

    assert operations[0].payload == {
        "project_id": str(project_id),
        "raw_content": "Canonical note body",
        "metadata": {"source": "batch", "title": "Human-facing label"},
    }


def test_graph_patch_validator_rejects_conflicting_note_content_alias() -> None:
    project_id = uuid4()
    operation = _patch_operation(
        project_id=project_id,
        entity_type="note",
        semantic_type="create_note",
        payload={
            "project_id": str(project_id),
            "raw_content": "Canonical note body",
            "text": "Conflicting provider body",
        },
    )
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id,
            name="Project",
        )
    )

    with pytest.raises(
        GraphDraftingError,
        match="Operation payload failed API validation",
    ):
        validator.operations_from_graph_patch(
            make_change_set(project_id),
            {
                "summary": "invalid",
                "uncertain_fields": [],
                "clarification_requests": [],
                "operations": [operation],
            },
        )


def test_graph_patch_validator_rejects_conflicting_note_titles() -> None:
    project_id = uuid4()
    operation = _patch_operation(
        project_id=project_id,
        entity_type="note",
        semantic_type="create_note",
        payload={
            "project_id": str(project_id),
            "raw_content": "Canonical note body",
            "title": "Conflicting provider title",
            "metadata": {"title": "Canonical metadata title"},
        },
    )
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id,
            name="Project",
        )
    )

    with pytest.raises(
        GraphDraftingError,
        match="Operation payload failed API validation",
    ):
        validator.operations_from_graph_patch(
            make_change_set(project_id),
            {
                "summary": "invalid",
                "uncertain_fields": [],
                "clarification_requests": [],
                "operations": [operation],
            },
        )


def test_graph_patch_validator_preserves_explicit_source_note_ids() -> None:
    project_id = uuid4()
    source_note_ids = [uuid4(), uuid4()]
    operation = _patch_operation(project_id=project_id)
    operation["source_refs"] = [
        {
            "label": "second figure",
            "quote": "panel B",
            "region": None,
            "source_note_ids": [str(source_note_ids[1])],
        }
    ]
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id, name="Project"
        )
    )

    operations = validator.operations_from_graph_patch(
        make_change_set(project_id, source_note_ids=source_note_ids),
        {
            "summary": "valid",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [operation],
        },
    )

    assert operations[0].source_refs[0]["source_note_ids"] == [str(source_note_ids[1])]
    assert operations[0].source_refs[0]["source_note_ids_resolution"] == "explicit"


@pytest.mark.parametrize("legacy_key", ["source_note_id", "note_id"])
def test_graph_patch_validator_normalizes_legacy_singular_source_note_id(legacy_key: str) -> None:
    project_id = uuid4()
    source_note_id = uuid4()
    operation = _patch_operation(project_id=project_id)
    operation["source_refs"] = [
        {"label": "legacy", "quote": "panel A", "region": None, legacy_key: str(source_note_id)}
    ]
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id, name="Project"
        )
    )

    operations = validator.operations_from_graph_patch(
        make_change_set(project_id, source_note_ids=[source_note_id]),
        {
            "summary": "valid",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [operation],
        },
    )

    source_ref = operations[0].source_refs[0]
    assert legacy_key not in source_ref
    assert source_ref["source_note_ids"] == [str(source_note_id)]
    assert source_ref["source_note_ids_resolution"] == "explicit"


def test_graph_patch_validator_keeps_missing_multi_source_ref_ambiguous() -> None:
    project_id = uuid4()
    source_note_ids = [uuid4(), uuid4()]
    operation = _patch_operation(project_id=project_id)
    operation["source_refs"] = [{"label": "bundle", "quote": "result", "region": None}]
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id, name="Project"
        )
    )

    operations = validator.operations_from_graph_patch(
        make_change_set(project_id, source_note_ids=source_note_ids),
        {
            "summary": "valid",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [operation],
        },
    )

    source_ref = operations[0].source_refs[0]
    assert source_ref["source_note_ids"] == [str(note_id) for note_id in source_note_ids]
    assert source_ref["source_note_ids_resolution"] == "ambiguous_bundle"


@pytest.mark.parametrize("source_note_ids", [[], None])
def test_graph_patch_validator_rejects_invalid_explicit_source_note_ids(
    source_note_ids: list[str] | None,
) -> None:
    project_id = uuid4()
    allowed_source_note_id = uuid4()
    operation = _patch_operation(project_id=project_id)
    operation["source_refs"] = [
        {"label": "figure", "quote": "result", "region": None, "source_note_ids": source_note_ids}
    ]
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id, name="Project"
        )
    )

    with pytest.raises(GraphDraftingError, match="non-empty list"):
        validator.operations_from_graph_patch(
            make_change_set(project_id, source_note_ids=[allowed_source_note_id]),
            {
                "summary": "invalid",
                "uncertain_fields": [],
                "clarification_requests": [],
                "operations": [operation],
            },
        )


def test_graph_patch_validator_rejects_cross_draft_and_duplicate_source_note_ids() -> None:
    project_id = uuid4()
    allowed_source_note_id = uuid4()
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=entity_id, name="Project"
        )
    )
    for ids, message in (
        ([str(uuid4())], "outside this draft's source notes"),
        ([str(allowed_source_note_id)] * 2, "must be unique"),
    ):
        operation = _patch_operation(project_id=project_id)
        operation["source_refs"] = [
            {"label": "figure", "quote": "result", "region": None, "source_note_ids": ids}
        ]
        with pytest.raises(GraphDraftingError, match=message):
            validator.operations_from_graph_patch(
                make_change_set(project_id, source_note_ids=[allowed_source_note_id]),
                {
                    "summary": "invalid",
                    "uncertain_fields": [],
                    "clarification_requests": [],
                    "operations": [operation],
                },
            )


def test_graph_patch_validator_allows_client_refs_during_review_validation() -> None:
    project_id = uuid4()
    seen_refs: list[tuple[EntityType, UUID]] = []

    def get_entity(entity_type: EntityType, entity_id: UUID) -> Project:
        seen_refs.append((entity_type, entity_id))
        return Project(project_id=entity_id, name="Project")

    validator = GraphPatchValidator(get_graph_entity=get_entity)
    graph_patch = {
        "summary": "valid",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [
            _patch_operation(
                project_id=project_id,
                entity_type="note",
                semantic_type="create_note",
                payload={
                    "project_id": str(project_id),
                    "raw_content": "Linked note",
                    "targets": [
                        {
                            "entity_type": "question",
                            "entity_id": {"$ref": "question-1"},
                        }
                    ],
                },
            )
        ],
    }

    operations = validator.operations_from_graph_patch(make_change_set(project_id), graph_patch)

    assert operations[0].payload["targets"][0]["entity_id"] == {"$ref": "question-1"}
    assert seen_refs == [(EntityType.PROJECT, project_id)]


def test_graph_patch_validator_rejects_empty_update_payload() -> None:
    project_id = uuid4()
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=uuid4(),
        sequence=1,
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.QUESTION,
        semantic_type=GraphDraftSemanticType.UPDATE_ENTITY,
        target_entity_id=uuid4(),
        payload={},
        rationale="An empty update must never rewrite provenance.",
    )
    validator = GraphPatchValidator(
        get_graph_entity=lambda entity_type, entity_id: Project(
            project_id=project_id,
            name="Project",
        )
    )

    with pytest.raises(ValidationError, match="must include at least one field"):
        validator.validate_operation(operation, operation.payload)


def _recording_validator(
    seen: list[tuple[EntityType, UUID]],
) -> GraphPatchValidator:
    def get_entity(entity_type: EntityType, entity_id: UUID) -> Any:
        seen.append((entity_type, entity_id))
        return SimpleNamespace(entity_type=entity_type, entity_id=entity_id)

    return GraphPatchValidator(get_graph_entity=get_entity)


def test_batch_metadata_contract_matches_api_and_rejects_nested_provenance() -> None:
    from lab_tracker.schemas import NoteCreate, NoteUpdate

    instructions = _batch_instructions()
    contract = json.loads(
        instructions.split("<trusted_note_metadata_contract>", 1)[1].split(
            "</trusted_note_metadata_contract>", 1
        )[0]
    )
    assert contract == {
        "create": NoteCreate.model_json_schema()["properties"]["metadata"],
        "update": NoteUpdate.model_json_schema()["properties"]["metadata"],
    }
    assert "Supporting note ID lists belong in source_refs.source_note_ids" in instructions
    assert "targets replaces its entire target list" in instructions
    assert "Adding a session target must not erase a supported question link" in instructions
    assert "rather than linking every near-duplicate variant" in instructions
    assert "shared subject words alone are insufficient" in instructions
    validator = _recording_validator([])
    source_ids = [str(uuid4())]
    invalid = make_operation(
        op=GraphChangeOp.UPDATE,
        entity_type=EntityType.NOTE,
        semantic_type=GraphDraftSemanticType.UPDATE_ENTITY,
        payload={"metadata": {"source_note_ids": source_ids}},
        target_entity_id=uuid4(),
    )
    with pytest.raises(ValidationError, match=r"metadata.*source_note_ids"):
        validator.validate_operation(invalid, invalid.payload)
    valid = invalid.model_copy(
        update={"payload": {"metadata": {"source_note_ids": json.dumps(source_ids)}}}
    )
    validator.validate_operation(valid, valid.payload)


def _exploration_payload(
    project_id: UUID,
    question_id: UUID,
    node_type: str,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "project_id": str(project_id),
        "node_type": node_type,
        "title": "Bootstrap path underpowered",
        "target": {"entity_type": "question", "entity_id": str(question_id)},
        **fields,
    }


def test_validator_accepts_record_dead_end_exploration_node() -> None:
    project_id, question_id = uuid4(), uuid4()
    seen: list[tuple[EntityType, UUID]] = []
    validator = _recording_validator(seen)
    operation = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_DEAD_END,
        payload=_exploration_payload(project_id, question_id, "dead_end", **dead_end_fields()),
    )

    validator.validate_operation(operation, operation.payload)

    assert (EntityType.PROJECT, project_id) in seen
    assert (EntityType.QUESTION, question_id) in seen


def test_validator_rejects_record_labels_with_mismatched_node_type() -> None:
    project_id, question_id = uuid4(), uuid4()
    validator = _recording_validator([])
    operation = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_DEAD_END,
        payload=_exploration_payload(
            project_id,
            question_id,
            "decision",
            choice="Paired bootstrap",
            alternatives_considered=["Mixed model"],
            rationale="Matches the design.",
        ),
    )

    with pytest.raises(ValidationError, match="record_dead_end requires node_type dead_end"):
        validator.validate_operation(operation, operation.payload)


@pytest.mark.parametrize(
    ("node_type", "fields", "missing"),
    [
        (
            "decision",
            {"choice": "Paired bootstrap", "rationale": "Matches the design."},
            "alternatives_considered",
        ),
        (
            "dead_end",
            {"hypothesis": "Intervals separate groups.", "failure_mode": "They overlapped."},
            "lesson",
        ),
        (
            "pivot",
            {"rationale": "Switch designs.", "invalidates_claim_id": str(uuid4())},
            "trigger",
        ),
    ],
)
def test_validator_rejects_exploration_node_missing_per_type_fields(
    node_type: str,
    fields: dict[str, Any],
    missing: str,
) -> None:
    validator = _recording_validator([])
    operation = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.CREATE_ENTITY,
        payload=_exploration_payload(uuid4(), uuid4(), node_type, **fields),
    )

    with pytest.raises(ValidationError, match=f"node_type {node_type} requires {missing}"):
        validator.validate_operation(operation, operation.payload)


def test_validator_rejects_pivot_without_exactly_one_invalidation() -> None:
    validator = _recording_validator([])
    base = {"trigger": "Bootstrap failed.", "rationale": "Mixed model fits the design."}

    neither = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_PIVOT,
        payload=_exploration_payload(uuid4(), uuid4(), "pivot", **base),
    )
    with pytest.raises(ValidationError, match="exactly one of invalidates_node_id"):
        validator.validate_operation(neither, neither.payload)

    both = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_PIVOT,
        payload=_exploration_payload(
            uuid4(),
            uuid4(),
            "pivot",
            invalidates_node_id=str(uuid4()),
            invalidates_claim_id=str(uuid4()),
            **base,
        ),
    )
    with pytest.raises(ValidationError, match="exactly one of invalidates_node_id"):
        validator.validate_operation(both, both.payload)

    dead_end_with_invalidation = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_DEAD_END,
        payload=_exploration_payload(
            uuid4(),
            uuid4(),
            "dead_end",
            invalidates_claim_id=str(uuid4()),
            **dead_end_fields(),
        ),
    )
    with pytest.raises(ValidationError, match="Only pivot exploration nodes"):
        validator.validate_operation(dead_end_with_invalidation, dead_end_with_invalidation.payload)


def test_validator_checks_exploration_reference_fields_exist() -> None:
    parent_id, claim_id = uuid4(), uuid4()
    seen: list[tuple[EntityType, UUID]] = []
    validator = _recording_validator(seen)
    operation = make_operation(
        op=GraphChangeOp.CREATE,
        entity_type=EntityType.EXPLORATION_NODE,
        semantic_type=GraphDraftSemanticType.RECORD_PIVOT,
        payload=_exploration_payload(
            uuid4(),
            uuid4(),
            "pivot",
            trigger="Bootstrap failed.",
            rationale="Mixed model fits the design.",
            invalidates_claim_id=str(claim_id),
            parent_node_ids=[str(parent_id)],
        ),
    )

    validator.validate_operation(operation, operation.payload)

    assert (EntityType.EXPLORATION_NODE, parent_id) in seen
    assert (EntityType.CLAIM, claim_id) in seen

    def missing_entity(entity_type: EntityType, entity_id: UUID) -> Any:
        if entity_type == EntityType.EXPLORATION_NODE:
            raise NotFoundError("Exploration node does not exist.")
        return SimpleNamespace()

    strict = GraphPatchValidator(get_graph_entity=missing_entity)
    with pytest.raises(ValidationError, match=f"unknown exploration_node ID: {parent_id}"):
        strict.validate_operation(operation, operation.payload)


def test_validator_abandon_question_requires_abandoned_status_and_terminal_reason() -> None:
    validator = _recording_validator([])
    question_id = uuid4()

    def abandon(payload: dict[str, Any]) -> GraphChangeOperation:
        return make_operation(
            op=GraphChangeOp.UPDATE,
            entity_type=EntityType.QUESTION,
            semantic_type=GraphDraftSemanticType.ABANDON_QUESTION,
            payload=payload,
            target_entity_id=question_id,
        )

    wrong_status = abandon({"status": "active", "terminal_reason": "Out of scope."})
    with pytest.raises(ValidationError, match="requires status abandoned"):
        validator.validate_operation(wrong_status, wrong_status.payload)

    no_reason = abandon({"status": "abandoned"})
    with pytest.raises(ValidationError, match="requires a terminal_reason"):
        validator.validate_operation(no_reason, no_reason.payload)

    valid = abandon({"status": "abandoned", "terminal_reason": "Out of scope."})
    validator.validate_operation(valid, valid.payload)


def test_validator_merge_questions_uses_refactor_request_schema() -> None:
    seen: list[tuple[EntityType, UUID]] = []
    validator = _recording_validator(seen)
    source_id, child_id = uuid4(), uuid4()

    def merge(payload: dict[str, Any]) -> GraphChangeOperation:
        return make_operation(
            op=GraphChangeOp.UPDATE,
            entity_type=EntityType.QUESTION,
            semantic_type=GraphDraftSemanticType.MERGE_QUESTIONS,
            payload=payload,
            target_entity_id=source_id,
        )

    question_update_shaped = merge({"text": "Merged question text", "status": "active"})
    with pytest.raises(ValidationError, match="failed API validation"):
        validator.validate_operation(question_update_shaped, question_update_shaped.payload)

    valid = merge(
        {
            "replacement": {
                "text": "Which contrast is testable this week?",
                "question_type": "hypothesis_driven",
                "status": "active",
            },
            "reason": "Two captures ask the same question.",
            "child_question_ids_to_reparent": [str(child_id)],
        }
    )
    validator.validate_operation(valid, valid.payload)
    assert (EntityType.QUESTION, source_id) in seen
    assert (EntityType.QUESTION, child_id) in seen


def test_validator_retire_note_reason_is_restricted() -> None:
    validator = _recording_validator([])
    note_id = uuid4()

    def retire(reason: str) -> GraphChangeOperation:
        return make_operation(
            op=GraphChangeOp.UPDATE,
            entity_type=EntityType.NOTE,
            semantic_type=GraphDraftSemanticType.RETIRE_NOTE,
            payload={"reason": reason},
            target_entity_id=note_id,
        )

    unreviewed = retire("archived_unreviewed")
    with pytest.raises(ValidationError, match="superseded or reviewed_not_relevant"):
        validator.validate_operation(unreviewed, unreviewed.payload)

    superseded = retire("superseded")
    validator.validate_operation(superseded, superseded.payload)


def test_graph_patch_validator_accepts_resolve_prediction_update_on_claim() -> None:
    seen: list[tuple[EntityType, UUID]] = []
    validator = _recording_validator(seen)
    claim_id, dataset_id = uuid4(), uuid4()

    supported = resolve_prediction_op(
        {"status": "supported", "supported_by_dataset_ids": [str(dataset_id)]},
        target_entity_id=claim_id,
    )
    validator.validate_operation(supported, supported.payload)
    assert (EntityType.CLAIM, claim_id) in seen
    assert (EntityType.DATASET, dataset_id) in seen

    rejected = resolve_prediction_op(
        {"status": "rejected", "terminal_reason": "The committed dataset showed no effect."},
        target_entity_id=claim_id,
    )
    validator.validate_operation(rejected, rejected.payload)


def test_graph_patch_validator_rejects_resolve_prediction_without_terminal_status_or_reason():
    validator = _recording_validator([])

    missing = resolve_prediction_op({"confidence": 90})
    with pytest.raises(ValidationError, match="status to supported or rejected"):
        validator.validate_operation(missing, missing.payload)

    still_testing = resolve_prediction_op({"status": "testing"})
    with pytest.raises(ValidationError, match="status to supported or rejected"):
        validator.validate_operation(still_testing, still_testing.payload)

    no_reason = resolve_prediction_op({"status": "rejected"})
    with pytest.raises(ValidationError, match="rejected requires terminal_reason"):
        validator.validate_operation(no_reason, no_reason.payload)

    blank_reason = resolve_prediction_op({"status": "rejected", "terminal_reason": "   "})
    with pytest.raises(ValidationError):
        validator.validate_operation(blank_reason, blank_reason.payload)


def test_graph_patch_validator_rejects_resolve_prediction_on_non_claim_target() -> None:
    validator = _recording_validator([])
    on_question = resolve_prediction_op(
        {"status": "abandoned", "terminal_reason": "x"},
        entity_type=EntityType.QUESTION,
    )
    with pytest.raises(ValidationError, match="cannot be used with update question"):
        validator.validate_operation(on_question, on_question.payload)
    as_create = resolve_prediction_op(
        {"project_id": str(uuid4()), "statement": "New", "confidence": 50},
        op=GraphChangeOp.CREATE,
    )
    with pytest.raises(ValidationError, match="cannot be used with create claim"):
        validator.validate_operation(as_create, as_create.payload)


def test_semantic_allowed_targets_cover_every_new_label() -> None:
    generic = {GraphDraftSemanticType.CREATE_ENTITY, GraphDraftSemanticType.UPDATE_ENTITY}
    assert set(_SEMANTIC_ALLOWED_TARGETS) == set(GraphDraftSemanticType) - generic
    for label in (
        GraphDraftSemanticType.RECORD_DECISION,
        GraphDraftSemanticType.RECORD_DEAD_END,
        GraphDraftSemanticType.RECORD_PIVOT,
    ):
        assert _SEMANTIC_ALLOWED_TARGETS[label] == {
            (GraphChangeOp.CREATE, EntityType.EXPLORATION_NODE)
        }
    assert _SEMANTIC_ALLOWED_TARGETS[GraphDraftSemanticType.ABANDON_QUESTION] == {
        (GraphChangeOp.UPDATE, EntityType.QUESTION)
    }
    assert _SEMANTIC_ALLOWED_TARGETS[GraphDraftSemanticType.MERGE_QUESTIONS] == {
        (GraphChangeOp.UPDATE, EntityType.QUESTION)
    }
    assert _SEMANTIC_ALLOWED_TARGETS[GraphDraftSemanticType.RETIRE_NOTE] == {
        (GraphChangeOp.UPDATE, EntityType.NOTE)
    }
