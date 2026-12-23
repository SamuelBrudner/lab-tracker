from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from lab_tracker.graph_draft_triage import TRIAGE_CLARIFICATIONS_KEY, clarification_id
from lab_tracker.models import (
    REVIEW_NOTE_KEY,
    REVIEWED_AT_KEY,
    REVIEWED_BY_KEY,
    EntityType,
    GraphChangeOp,
    GraphChangeOperation,
    GraphChangeOperationStatus,
    GraphChangeSet,
    GraphChangeSetStatus,
    GraphDraftSemanticType,
    Question,
    QuestionType,
    utc_now,
)
from lab_tracker.services.graph_draft_batch_policy import BatchReviewer, context_owner_for
from lab_tracker.services.graph_draft_context import (
    PENDING_PROPOSALS_CHAR_BUDGET,
    PENDING_PROPOSALS_ITEM_LIMIT,
    RECENT_DRAFT_CONTEXT_CHAR_BUDGET,
    RECENT_DRAFT_CONTEXT_ITEM_LIMIT,
    RECENT_REJECTIONS_ITEM_LIMIT,
    REVIEW_MEMORY_NOT_SCOPED_WARNING,
    REVIEW_MEMORY_NOTE_MAX_CHARS,
    GraphContextBuilder,
    _graph_batch_context_summary,
)
from lab_tracker.services.graph_draft_revision_hints import (
    REJECTED_REDRAFT_HEADING,
    REVISION_HEADING,
    compose_rejected_redraft_hint,
    compose_revise_hint,
    prior_rejection_summary,
)
from tests.graph_drafts.record_helpers import make_change_set, stub_builder


def _review_change_set(
    project_id: UUID,
    *,
    status: GraphChangeSetStatus,
    review_assignee_user_id: UUID | None = None,
    created_by_user_id: UUID | None = None,
    created_at_offset: timedelta = timedelta(),
    reviewed_by: str | None = None,
    reviewed_at_offset: timedelta | None = None,
    review_note: str | None = None,
) -> GraphChangeSet:
    now = utc_now()
    return GraphChangeSet(
        change_set_id=uuid4(),
        project_id=project_id,
        source_note_id=uuid4(),
        model="fake-gpt",
        prompt_version="test",
        status=status,
        review_assignee_user_id=review_assignee_user_id,
        created_by_user_id=created_by_user_id,
        created_at=now - created_at_offset,
        reviewed_by=reviewed_by,
        reviewed_at=(now - reviewed_at_offset) if reviewed_at_offset is not None else None,
        review_note=review_note,
    )


def _add_operation(
    change_set: GraphChangeSet,
    *,
    op: GraphChangeOp = GraphChangeOp.CREATE,
    entity_type: EntityType = EntityType.QUESTION,
    semantic_type: GraphDraftSemanticType = GraphDraftSemanticType.SUGGEST_NEW_QUESTION,
    payload: dict[str, Any] | None = None,
    target_entity_id: UUID | None = None,
    status: GraphChangeOperationStatus = GraphChangeOperationStatus.PROPOSED,
    review_note: str | None = None,
    rejected_by: str | None = None,
    rejected_ago: timedelta | None = None,
) -> GraphChangeOperation:
    error_metadata: dict[str, Any] = {}
    if rejected_by is not None:
        error_metadata = {
            REVIEWED_BY_KEY: rejected_by,
            REVIEWED_AT_KEY: (utc_now() - (rejected_ago or timedelta())).isoformat(),
            REVIEW_NOTE_KEY: review_note,
        }
    operation = GraphChangeOperation(
        operation_id=uuid4(),
        change_set_id=change_set.change_set_id,
        sequence=len(change_set.operations) + 1,
        op=op,
        entity_type=entity_type,
        semantic_type=semantic_type,
        payload=payload if payload is not None else {"text": "Does pooling change the result?"},
        target_entity_id=target_entity_id,
        status=status,
        review_note=review_note,
        error_metadata=error_metadata,
    )
    change_set.operations.append(operation)
    return operation


def _review_memory_builder(change_sets: list[GraphChangeSet]) -> GraphContextBuilder:
    def get_question(question_id: UUID) -> Question:
        return Question(
            question_id=question_id,
            project_id=uuid4(),
            text=f"Existing question {question_id}",
            question_type=QuestionType.DESCRIPTIVE,
        )

    return stub_builder(
        questions=SimpleNamespace(get_question=get_question),
        review_memory=SimpleNamespace(
            list_review_memory_change_sets=lambda project_id, *, statuses, limit: [
                item for item in change_sets if item.status in statuses
            ][:limit]
        ),
    )


def test_batch_packet_review_memory_lists_reviewer_pending_proposals() -> None:
    project_id, reviewer, other = uuid4(), uuid4(), uuid4()
    existing_question_id = uuid4()
    assigned = _review_change_set(
        project_id,
        status=GraphChangeSetStatus.READY,
        review_assignee_user_id=reviewer,
        created_at_offset=timedelta(hours=2),
    )
    _add_operation(assigned, payload={"text": "Do pooled notes support a merged observation?"})
    _add_operation(
        assigned,
        op=GraphChangeOp.UPDATE,
        semantic_type=GraphDraftSemanticType.UPDATE_ENTITY,
        payload={"status": "active"},
        target_entity_id=existing_question_id,
    )
    _add_operation(assigned, status=GraphChangeOperationStatus.REJECTED)
    authored_unassigned = _review_change_set(
        project_id,
        status=GraphChangeSetStatus.SUBMITTED,
        created_by_user_id=reviewer,
        created_at_offset=timedelta(hours=1),
    )
    _add_operation(authored_unassigned, payload={"text": "Is lane 2 the same gel?"})
    someone_elses = _review_change_set(
        project_id, status=GraphChangeSetStatus.READY, review_assignee_user_id=other
    )
    _add_operation(someone_elses, payload={"text": "Not this reviewer's proposal"})
    already_committed = _review_change_set(
        project_id, status=GraphChangeSetStatus.COMMITTED, review_assignee_user_id=reviewer
    )
    _add_operation(already_committed, payload={"text": "Committed already"})
    builder = _review_memory_builder(
        [assigned, authored_unassigned, someone_elses, already_committed]
    )

    memory = builder.build_review_memory(
        project_ids={project_id},
        context_owner=BatchReviewer(reviewer=str(reviewer), reviewer_user_id=reviewer),
        now=utc_now(),
    )

    assert memory["reviewer_scoped"] is True
    assert memory["reviewer_user_id"] == str(reviewer)
    assert memory["pending_proposals_truncated"] is False
    # Newest change set first; the rejected operation and other reviewers' sets are absent.
    assert [item["change_set_id"] for item in memory["pending_proposals"]] == [
        str(authored_unassigned.change_set_id),
        str(assigned.change_set_id),
        str(assigned.change_set_id),
    ]
    assert memory["pending_proposals"][0] == {
        "change_set_id": str(authored_unassigned.change_set_id),
        "change_set_status": "submitted",
        "semantic_type": "suggest_new_question",
        "op": "create",
        "entity_type": "question",
        "target": "Is lane 2 the same gel?",
    }
    assert memory["pending_proposals"][2]["target"] == f"Existing question {existing_question_id}"
    assert memory["recent_rejections"] == []

    summary = _graph_batch_context_summary(
        {"batch_notes": [], "source_artifacts": [], "projects": [], "review_memory": memory}
    )
    assert summary["counts"]["pending_proposals"] == 3
    assert summary["counts"]["recent_rejections"] == 0
    assert summary["review_memory"] == {
        "reviewer_scoped": True,
        "pending_proposals": 3,
        "recent_rejections": 0,
        "recent_draft_context": 0,
        "pending_proposals_truncated": False,
    }
    assert REVIEW_MEMORY_NOT_SCOPED_WARNING not in summary["warnings"]


def test_batch_packet_review_memory_caps_pending_items_and_chars() -> None:
    project_id, reviewer = uuid4(), uuid4()
    owner = BatchReviewer(reviewer=str(reviewer), reviewer_user_id=reviewer)

    many = _review_change_set(
        project_id, status=GraphChangeSetStatus.READY, review_assignee_user_id=reviewer
    )
    for index in range(PENDING_PROPOSALS_ITEM_LIMIT + 1):
        _add_operation(many, payload={"text": f"Proposal {index}"})
    capped = _review_memory_builder([many]).build_review_memory(
        project_ids={project_id}, context_owner=owner, now=utc_now()
    )
    assert len(capped["pending_proposals"]) == PENDING_PROPOSALS_ITEM_LIMIT
    assert capped["pending_proposals_truncated"] is True

    oversized = _review_change_set(
        project_id, status=GraphChangeSetStatus.READY, review_assignee_user_id=reviewer
    )
    for index in range(PENDING_PROPOSALS_ITEM_LIMIT):
        _add_operation(oversized, payload={"text": f"{index}:" + ("x" * 600)})
    budgeted = _review_memory_builder([oversized]).build_review_memory(
        project_ids={project_id}, context_owner=owner, now=utc_now()
    )
    items = budgeted["pending_proposals"]
    assert 0 < len(items) < PENDING_PROPOSALS_ITEM_LIMIT
    assert budgeted["pending_proposals_truncated"] is True
    assert len(json.dumps(items, sort_keys=True)) <= PENDING_PROPOSALS_CHAR_BUDGET
    assert all(len(item["target"]) <= REVIEW_MEMORY_NOTE_MAX_CHARS for item in items)


def test_batch_packet_review_memory_recent_rejections_are_reviewer_and_window_scoped() -> None:
    project_id, reviewer, other = uuid4(), uuid4(), uuid4()
    owner = BatchReviewer(reviewer=str(reviewer), reviewer_user_id=reviewer)

    per_operation = _review_change_set(
        project_id, status=GraphChangeSetStatus.COMMITTED, review_assignee_user_id=reviewer
    )
    recent = _add_operation(
        per_operation,
        payload={"text": "Rejected three days ago"},
        status=GraphChangeOperationStatus.REJECTED,
        review_note="Not a question",
        rejected_by=str(reviewer),
        rejected_ago=timedelta(days=3),
    )
    _add_operation(
        per_operation,
        payload={"text": "Rejected twenty days ago"},
        status=GraphChangeOperationStatus.REJECTED,
        review_note="Too old to matter",
        rejected_by=str(reviewer),
        rejected_ago=timedelta(days=20),
    )
    _add_operation(
        per_operation,
        payload={"text": "Rejected by someone else"},
        status=GraphChangeOperationStatus.REJECTED,
        review_note="Other reviewer",
        rejected_by=str(other),
        rejected_ago=timedelta(days=1),
    )
    _add_operation(
        per_operation,
        payload={"text": "Rejected without a note"},
        status=GraphChangeOperationStatus.REJECTED,
        rejected_by=str(reviewer),
        rejected_ago=timedelta(days=1),
    )
    whole_set = _review_change_set(
        project_id,
        status=GraphChangeSetStatus.REJECTED,
        review_assignee_user_id=reviewer,
        reviewed_by=str(reviewer),
        reviewed_at_offset=timedelta(days=2),
        review_note="n" * 300,
    )
    first_of_set = _add_operation(whole_set, payload={"text": "Whole set, op one"})
    second_of_set = _add_operation(whole_set, payload={"text": "Whole set, op two"})
    builder = _review_memory_builder([per_operation, whole_set])

    memory = builder.build_review_memory(
        project_ids={project_id}, context_owner=owner, now=utc_now()
    )

    rejections = memory["recent_rejections"]
    assert [item["operation_id"] for item in rejections] == sorted(
        [str(first_of_set.operation_id), str(second_of_set.operation_id)]
    ) + [str(recent.operation_id)]
    assert rejections[0]["note"] == "n" * REVIEW_MEMORY_NOTE_MAX_CHARS
    assert rejections[0]["change_set_id"] == str(whole_set.change_set_id)
    assert rejections[-1] == {
        "change_set_id": str(per_operation.change_set_id),
        "operation_id": str(recent.operation_id),
        "semantic_type": "suggest_new_question",
        "op": "create",
        "entity_type": "question",
        "target": "Rejected three days ago",
        "note": "Not a question",
        "rejected_at": recent.error_metadata[REVIEWED_AT_KEY],
    }

    flood = _review_change_set(
        project_id,
        status=GraphChangeSetStatus.REJECTED,
        review_assignee_user_id=reviewer,
        reviewed_by=str(reviewer),
        reviewed_at_offset=timedelta(hours=1),
        review_note="Newest rejection",
    )
    for index in range(RECENT_REJECTIONS_ITEM_LIMIT + 5):
        _add_operation(flood, payload={"text": f"Flood {index}"})
    capped = _review_memory_builder([per_operation, whole_set, flood]).build_review_memory(
        project_ids={project_id}, context_owner=owner, now=utc_now()
    )
    assert len(capped["recent_rejections"]) == RECENT_REJECTIONS_ITEM_LIMIT
    assert {item["change_set_id"] for item in capped["recent_rejections"]} == {
        str(flood.change_set_id)
    }


def test_recent_draft_context_preserves_openings_and_attributed_answers_with_scope() -> None:
    project_id, reviewer = uuid4(), uuid4()
    now = utc_now()
    prior = _review_change_set(
        project_id, status=GraphChangeSetStatus.COMMITTED, review_assignee_user_id=reviewer
    )
    prior.summary = "I could not place capture A. Record a session target next time.\n\nThe day..."
    prior.uncertain_fields = ["Capture A has no session target"]
    question = "Which session does capture A belong to?"
    prior.clarification_requests = [question, "What does the label B mean?"]
    prior.updated_at = now - timedelta(hours=1)
    prior.review_metadata = {
        TRIAGE_CLARIFICATIONS_KEY: {
            clarification_id(question): {
                "status": "answered",
                "answer": "The afternoon session",
                "reviewed_by": str(reviewer),
                "reviewed_at": now.isoformat(),
            },
        },
    }
    omitted = []
    for project, assignee, status, age in [
        (project_id, uuid4(), GraphChangeSetStatus.READY, 0),
        (uuid4(), reviewer, GraphChangeSetStatus.READY, 0),
        (project_id, reviewer, GraphChangeSetStatus.FAILED, 0),
        (project_id, reviewer, GraphChangeSetStatus.READY, 15),
    ]:
        draft = _review_change_set(project, status=status, review_assignee_user_id=assignee)
        draft.summary = "Outside this run's history"
        draft.updated_at = now - timedelta(days=age)
        omitted.append(draft)
    builder = _review_memory_builder([])
    memory = builder.build_review_memory(
        project_ids={project_id},
        context_owner=BatchReviewer(str(reviewer), reviewer),
        now=now,
        change_sets=[prior, *omitted],
    )
    history = memory["recent_draft_context"]
    assert len(history) == 1
    assert history[0]["summary"] == prior.summary
    assert history[0]["uncertain_fields"] == prior.uncertain_fields
    assert history[0]["source_note_ids"] == [str(prior.source_note_id)]
    assert history[0]["clarifications"][0] == {
        "question": question,
        "status": "answered",
        "answer": "The afternoon session",
        "reviewed_by": str(reviewer),
        "reviewed_at": now.isoformat(),
    }
    assert history[0]["clarifications"][1]["status"] == "unanswered"
    assert history[0]["clarifications"][1]["answer"] is None
    # Assembly must leave the stored generation input and source material untouched.
    assert prior.context_packet == {}
    assert prior.clarification_requests == [question, "What does the label B mean?"]


def test_recent_draft_context_bounds_history_text_and_total_json() -> None:
    project_id, reviewer = uuid4(), uuid4()
    now = utc_now()
    drafts = []
    for index in range(RECENT_DRAFT_CONTEXT_ITEM_LIMIT + 2):
        draft = _review_change_set(
            project_id, status=GraphChangeSetStatus.READY, review_assignee_user_id=reviewer
        )
        draft.summary = f"Draft {index}: " + "s" * 4_000
        draft.updated_at = now - timedelta(minutes=index)
        drafts.append(draft)
    builder = _review_memory_builder([])
    owner = BatchReviewer(str(reviewer), reviewer)
    history = builder.build_review_memory(
        project_ids={project_id}, context_owner=owner, now=now, change_sets=drafts
    )["recent_draft_context"]
    assert len(history) == RECENT_DRAFT_CONTEXT_ITEM_LIMIT
    assert history[0]["change_set_id"] == str(drafts[0].change_set_id)
    assert len(history[0]["summary"]) == 2_000

    question = "Which session? " + "q" * 1_000
    for draft in drafts:
        draft.uncertain_fields = ["u" * 1_000] * 10
        draft.clarification_requests = [question + str(i) for i in range(10)]
        draft.review_metadata = {
            TRIAGE_CLARIFICATIONS_KEY: {
                clarification_id(q): {"status": "answered", "answer": "a" * 4_000}
                for q in draft.clarification_requests
            }
        }
    history = builder.build_review_memory(
        project_ids={project_id}, context_owner=owner, now=now, change_sets=drafts
    )["recent_draft_context"]
    assert 0 < len(history) < RECENT_DRAFT_CONTEXT_ITEM_LIMIT
    assert len(json.dumps(history, sort_keys=True)) <= RECENT_DRAFT_CONTEXT_CHAR_BUDGET
    assert len(history[0]["uncertain_fields"]) == 5
    assert len(history[0]["clarifications"]) == 5
    assert len(history[0]["clarifications"][0]["question"]) == 500
    assert len(history[0]["clarifications"][0]["answer"]) == 1_000


def test_review_memory_reuses_change_sets_the_builder_already_loaded() -> None:
    project_id, reviewer = uuid4(), uuid4()
    older = _review_change_set(
        project_id,
        status=GraphChangeSetStatus.READY,
        review_assignee_user_id=reviewer,
        created_at_offset=timedelta(hours=2),
    )
    _add_operation(older, payload={"text": "Is lane 2 the same gel?"})
    newer = _review_change_set(
        project_id, status=GraphChangeSetStatus.READY, review_assignee_user_id=reviewer
    )
    _add_operation(newer, payload={"text": "Do pooled notes support a merged observation?"})
    owner = BatchReviewer(reviewer=str(reviewer), reviewer_user_id=reviewer)
    loaded = _review_memory_builder([older, newer]).build_review_memory(
        project_ids={project_id}, context_owner=owner, now=utc_now()
    )

    def refuse(*_args: Any, **_kwargs: Any) -> list[GraphChangeSet]:
        raise AssertionError("review memory queried the change sets again")

    preloaded = [older, newer]
    reused = stub_builder(
        review_memory=SimpleNamespace(list_review_memory_change_sets=refuse)
    ).build_review_memory(
        project_ids={project_id}, context_owner=owner, now=utc_now(), change_sets=preloaded
    )

    assert reused == loaded
    # Still newest first, and the caller's list is left as it was.
    assert [item["change_set_id"] for item in reused["pending_proposals"]] == [
        str(newer.change_set_id),
        str(older.change_set_id),
    ]
    assert preloaded == [older, newer]


def test_batch_packet_review_memory_without_reviewer_is_empty_and_flagged() -> None:
    project_id = uuid4()
    change_set = _review_change_set(
        project_id, status=GraphChangeSetStatus.READY, review_assignee_user_id=uuid4()
    )
    _add_operation(change_set)
    builder = _review_memory_builder([change_set])
    empty = {
        "reviewer_scoped": False,
        "reviewer_user_id": None,
        "pending_proposals": [],
        "pending_proposals_truncated": False,
        "recent_rejections": [],
        "recent_draft_context": [],
    }

    assert (
        builder.build_review_memory(project_ids={project_id}, context_owner=None, now=utc_now())
        == empty
    )
    legacy = BatchReviewer(reviewer="legacy-reviewer", reviewer_user_id=None)
    assert (
        builder.build_review_memory(project_ids={project_id}, context_owner=legacy, now=utc_now())
        == empty
    )
    without_records = stub_builder(review_memory=None)
    assert (
        without_records.build_review_memory(
            project_ids={project_id},
            context_owner=BatchReviewer(reviewer="u", reviewer_user_id=uuid4()),
            now=utc_now(),
        )
        == empty
    )

    summary = _graph_batch_context_summary(
        {"batch_notes": [], "source_artifacts": [], "projects": [], "review_memory": empty}
    )
    assert REVIEW_MEMORY_NOT_SCOPED_WARNING in summary["warnings"]
    assert summary["review_memory"]["reviewer_scoped"] is False
    # Packets from before review memory existed summarize the same way.
    legacy_summary = _graph_batch_context_summary(
        {"batch_notes": [], "source_artifacts": [], "projects": []}
    )
    assert REVIEW_MEMORY_NOT_SCOPED_WARNING in legacy_summary["warnings"]
    assert legacy_summary["counts"]["pending_proposals"] == 0


def test_context_owner_for_prefers_assignee_then_actor() -> None:
    assignee_id, actor_id = uuid4(), uuid4()
    actor = SimpleNamespace(user_id=actor_id)

    assert context_owner_for("legacy", assignee_id, actor) == BatchReviewer(
        reviewer="legacy", reviewer_user_id=assignee_id
    )
    assert context_owner_for(None, assignee_id, actor) == BatchReviewer(
        reviewer=str(assignee_id), reviewer_user_id=assignee_id
    )
    assert context_owner_for("legacy", None, actor) == BatchReviewer(
        reviewer="legacy", reviewer_user_id=None
    )
    assert context_owner_for(None, None, actor) == BatchReviewer(
        reviewer=str(actor_id), reviewer_user_id=actor_id
    )
    assert context_owner_for(None, None, None) is None


def test_compose_revise_hint_includes_operation_review_notes() -> None:
    change_set = make_change_set(uuid4())
    noted = _add_operation(
        change_set,
        status=GraphChangeOperationStatus.REJECTED,
        review_note="  Not a question  ",
        payload={"text": "Rig 2 Fly 12"},
    )
    silent = _add_operation(change_set, payload={"text": "Keep this one"})

    hint = compose_revise_hint(
        [noted, silent],
        "Drop the identifier.",
        attachment_labels=["whiteboard.png"],
    )

    assert hint.startswith(REVISION_HEADING + " You previously proposed")
    assert "[rejected] suggest_new_question on question" in hint
    assert "(reviewer note: Not a question)" in hint
    assert hint.count("(reviewer note:") == 1
    assert "Reviewer feedback (authoritative): Drop the identifier." in hint
    assert "whiteboard.png" in hint
    with pytest.raises(ValueError, match="Unknown revision hint heading"):
        compose_revise_hint([noted], "x", heading="SOMETHING ELSE.")


def test_compose_rejected_redraft_hint_uses_change_set_review_note_and_fences_operations() -> None:
    rejected = _review_change_set(
        uuid4(),
        status=GraphChangeSetStatus.REJECTED,
        reviewed_by="reviewer",
        reviewed_at_offset=timedelta(hours=1),
        review_note="Try a different framing.",
    )
    _add_operation(
        rejected,
        status=GraphChangeOperationStatus.REJECTED,
        review_note="Not a question",
        payload={"text": "Rig 2 Fly 12"},
    )

    hint = compose_rejected_redraft_hint(rejected, user_hint="focus on controls")

    assert hint.startswith("focus on controls\n\n" + REJECTED_REDRAFT_HEADING)
    assert "A prior draft for this note was rejected by its reviewer" in hint
    fenced = hint.split("<prior_proposed_operations>\n", 1)[1].split(
        "\n</prior_proposed_operations>", 1
    )[0]
    assert "[rejected] suggest_new_question on question" in fenced
    assert "(reviewer note: Not a question)" in fenced
    assert "Reviewer feedback (authoritative): Try a different framing." in hint

    rejected.review_note = "   "
    bare = compose_rejected_redraft_hint(rejected, user_hint=None)
    assert bare.startswith(REJECTED_REDRAFT_HEADING)
    assert "(no review note recorded)" in bare

    summary = prior_rejection_summary(rejected)
    assert summary["change_set_id"] == str(rejected.change_set_id)
    assert summary["reviewed_by"] == "reviewer"
    assert summary["reviewed_at"] == rejected.reviewed_at.isoformat()
    assert summary["rejected_operation_count"] == 1
