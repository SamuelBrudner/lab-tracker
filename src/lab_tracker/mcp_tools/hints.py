"""Structured MCP tool response hints."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID

from lab_tracker.mcp_api_client import (
    GRAPH_NEIGHBORHOOD_ENTITY_TYPE_VALUES,
    JsonObject,
    LabTrackerAPIError,
)


def next_action(
    tool: str | None,
    reason: str,
    *,
    arguments: JsonObject | None = None,
    action: str | None = None,
) -> JsonObject:
    payload: JsonObject = {
        "tool": tool,
        "arguments": arguments or {},
        "reason": reason,
    }
    if action is not None:
        payload["action"] = action
    return payload


def with_next_action(payload: JsonObject, hint: JsonObject) -> JsonObject:
    if "next_action" in payload:
        return payload
    enriched = dict(payload)
    enriched["next_action"] = hint
    return enriched


ORIENTATION_CHECKPOINT_ACTION = "suggest_orientation_checkpoint"
# Every list a decision-context packet fills from the project's records.
_DECISION_CONTEXT_RECORD_LISTS = (
    "questions",
    "notes",
    "sessions",
    "datasets",
    "analyses",
    "claims",
    "visualizations",
    "exploration_nodes",
)


def _project_labels(data: object) -> Iterator[object]:
    """Only inspect protocol fields. A note's own metadata can refer to other studies."""
    if isinstance(data, list):
        for record in data:
            if isinstance(record, dict) and "project_id" in record:
                yield record["project_id"]
        return
    if not isinstance(data, dict):
        return
    scope = data.get("scope")
    project = scope.get("project") if isinstance(scope, dict) else None
    writes = data.get("write_front_door")
    target = writes.get("resolved_scope") if isinstance(writes, dict) else None
    for record in (data, project, data.get("project"), data.get("coverage"), target):
        if isinstance(record, dict) and "project_id" in record:
            yield record["project_id"]
    if isinstance(target, dict):
        ref = target.get("project")
        if isinstance(ref, dict) and "entity_id" in ref:
            yield ref["entity_id"]
    for name in _DECISION_CONTEXT_RECORD_LISTS:
        records = data.get(name)
        if isinstance(records, list):
            yield from _project_labels(records)


def _response_projects(payload: JsonObject) -> Iterator[object]:
    yield from _project_labels(payload.get("data"))
    action = payload.get("next_action")
    arguments = action.get("arguments") if isinstance(action, dict) else None
    if isinstance(arguments, dict) and "project_id" in arguments:
        yield arguments["project_id"]


def check_project_scope(payload: JsonObject, project_id: str | None) -> None:
    """Keep records and suggested writes in the requested or search-resolved project."""
    expected = _project_uuid(project_id) or project_id
    for value in _response_projects(payload):
        actual = _project_uuid(value) or value
        if expected is None:
            expected = actual
        if not isinstance(actual, str) or not actual or actual != expected:
            raise LabTrackerAPIError(
                "The response belongs to a different project. Check the project and retry.",
                code="project_mismatch",
            )


def _has_review_activity(coverage: object) -> bool:
    if not isinstance(coverage, dict):
        return False
    return coverage.get("last_capture_at") is not None or any(
        coverage.get(key)
        for key in (
            "oldest_unreviewed_at",
            "unreviewed_count",
            "unplaced_count",
            "archived_unreviewed_count",
            "pending_change_sets",
            "open_clarification_requests",
        )
    )


def _empty_count(count: object) -> bool:
    if not isinstance(count, dict):
        return False
    total = count.get("total")
    statuses = count.get("by_status", {})
    return (
        type(total) is int
        and total == 0
        and isinstance(statuses, dict)
        and all(type(n) is int and n == 0 for n in statuses.values())
    )


def empty_project_id(overview: JsonObject) -> str | None:
    """The project id when a graph-overview payload shows no records at all.

    Empty means every persisted graph type counts zero and nothing was ever
    captured. Anything else, including a payload without those fields (an
    error, an older server), is not called empty, so the hint is never guessed.
    """

    data = overview.get("data")
    if not isinstance(data, dict):
        return None
    counts = data.get("counts")
    coverage = data.get("coverage")
    project = data.get("project")
    if not isinstance(counts, dict) or not isinstance(coverage, dict):
        return None
    if not counts.keys() >= set(GRAPH_NEIGHBORHOOD_ENTITY_TYPE_VALUES):
        return None
    if any(data.get(key) for key in ("open_goals", "open_questions", "recent_nodes")):
        return None
    if not isinstance(project, dict) or "last_capture_at" not in coverage:
        return None
    if _has_review_activity(coverage):
        return None
    if not _project_uuid(coverage.get("project_id")):
        return None
    if not all(_empty_count(count) for count in counts.values()):
        return None
    return _project_uuid(project.get("project_id"))


def empty_decision_context_project_id(payload: JsonObject) -> str | None:
    """The scoped project id when a decision-context packet holds no records.

    Only a hint to confirm with the graph overview: the packet's lists are
    query- and filter-bound, so empty lists alone do not prove an empty project.
    """

    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    for name in _DECISION_CONTEXT_RECORD_LISTS:
        records = data.get(name)
        if not isinstance(records, list) or records:
            return None
    scope = data.get("scope")
    if (
        not isinstance(scope, dict)
        or scope.get("anchors")
        or _has_review_activity(data.get("coverage"))
    ):
        return None
    project = scope.get("project")
    return _project_uuid(project.get("project_id") if isinstance(project, dict) else None)


def _project_uuid(value: object) -> str | None:
    """A canonical project UUID, or ``None``: returned fields are untrusted, and
    this one is written into the hint an agent reads."""

    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def orientation_checkpoint_hint(project_id: str) -> JsonObject:
    """Suggest the web app's Orient checkpoint for a project with no records."""

    return next_action(
        None,
        "This project has no records yet: every graph type counts zero and "
        "nothing has been captured. Suggest once per session that the person "
        'use "Orient me to this project" in the Lab Tracker web app '
        f"(/app/projects/{project_id}/onboarding). It records one attributed "
        "checkpoint of where the work stands, its live questions, and the next "
        "move, and capture continues from there; earlier history is not "
        "imported. Project contributors and owners can record it; a viewer "
        'sees "View project orientation" there and needs edit access first. '
        "Orienting is the person's action, so do not create records for it.",
        action=ORIENTATION_CHECKPOINT_ACTION,
    )


def with_orientation_hint(payload: JsonObject, overview: JsonObject) -> JsonObject:
    """``payload`` with the orientation hint when ``overview`` shows no records.

    A ``next_action`` the payload already carries wins, as in
    :func:`with_next_action`.
    """

    project_id = empty_project_id(overview)
    if project_id is None or "next_action" in payload:
        return payload
    enriched = dict(payload)
    enriched["next_action"] = orientation_checkpoint_hint(project_id)
    return enriched
