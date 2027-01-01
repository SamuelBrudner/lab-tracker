"""Validate the saved question and its history before reporting a replacement."""

from uuid import UUID

from pydantic import ValidationError

from lab_tracker.mcp_api_client import JsonObject, LabTrackerAPIError, next_action_arguments
from lab_tracker.models import QuestionRefactor
from lab_tracker.schemas import ListEnvelope, QuestionRefactorResult


def _matches(change: QuestionRefactor, question_id: UUID) -> bool:
    source = change.source_question_id
    replacement = change.replacement_question_id
    return (
        source != replacement
        and question_id in (source, replacement)
        and change.source_snapshot.get("question_id") == str(source)
        and change.replacement_snapshot.get("question_id") == str(replacement)
        and change.source_snapshot.get("project_id") == str(change.project_id)
        and change.replacement_snapshot.get("project_id") == str(change.project_id)
    )


def checked_history(payload: JsonObject, question_id: str, offset: int) -> JsonObject:
    invalid = LabTrackerAPIError(
        "Could not verify the question history. Reload it before making changes.",
        code="invalid_response",
    )
    try:
        page = ListEnvelope[QuestionRefactor].model_validate(payload)
    except ValidationError:
        raise invalid from None
    expected = UUID(question_id)
    rows = page.data
    meta = page.meta
    target = next_action_arguments(payload).get("question_id", question_id)
    if (
        payload.get("error") is not None
        or str(target).lower() != question_id.lower()
        or meta.offset != offset
        or len(rows) != min(meta.limit, max(0, meta.total - offset))
        or len({row.refactor_id for row in rows}) != len(rows)
        or len({row.project_id for row in rows}) > 1
        or any(not _matches(row, expected) for row in rows)
    ):
        raise invalid
    return payload


def _selected(actual: object, requested: list[str] | None) -> bool:
    return (
        isinstance(actual, list)
        and len(actual) == len(requested or [])
        and sorted(str(value).lower() for value in actual)
        == sorted(value.lower() for value in requested or [])
    )


def checked_replacement(
    payload: JsonObject,
    *,
    question_id: str,
    text: str,
    reason: str,
    status: str,
    question_type: str,
    hypothesis: str | None,
    parents: list[str] | None,
    children: list[str] | None,
    notes: list[str] | None,
) -> JsonObject:
    invalid = LabTrackerAPIError(
        "Could not confirm the question replacement.", code="invalid_response"
    )
    try:
        result = QuestionRefactorResult.model_validate(payload.get("data"))
    except ValidationError:
        raise invalid from None
    old, new, change = result.source_question, result.replacement_question, result.refactor
    moves = change.relationship_changes
    expected = UUID(question_id)
    if parents is None:
        parents = [str(parent) for parent in old.parent_question_ids]
    if (
        payload.get("error") is not None
        or not _matches(change, expected)
        or not (expected == old.question_id == change.source_question_id)
        or not (old.project_id == new.project_id == change.project_id)
        or not (old.superseded_by_question_id == new.question_id == change.replacement_question_id)
        or new.supersedes_question_id != old.question_id
        or old.status != "superseded"
        or new.text != text.strip()
        or new.hypothesis != (hypothesis.strip() if hypothesis else None)
        or not _selected(new.parent_question_ids, parents)
        or change.replacement_snapshot.get("text") != new.text
        or new.status != status
        or new.question_type != question_type
        or change.reason != reason.strip()
        or not _selected(moves.get("child_question_ids_reparented"), children)
        or not _selected(moves.get("note_ids_retargeted"), notes)
    ):
        raise invalid
    return {"data": payload["data"]}
