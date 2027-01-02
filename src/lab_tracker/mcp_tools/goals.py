"""Confirm the selected goal or link before an agent acts on a saved record."""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter

from lab_tracker.goals_attributes import validate_goal_attributes
from lab_tracker.mcp_api_client import UNAVAILABLE_CODE, JsonObject, LabTrackerAPIError
from lab_tracker.mcp_tools.hints import next_action
from lab_tracker.models import Goal, GoalLink


def checked_goal(call: Callable[..., JsonObject], **fields: Any) -> JsonObject:
    payload = call(**fields)
    invalid = LabTrackerAPIError("Could not verify the goal.", code="invalid_response")
    try:
        goal = Goal.model_validate(payload.get("data"))
        expected = {
            key: value
            for key, value in fields.items()
            if value is not None
            and key not in {"clear_external_ref", "clear_target_date", "origin"}
        }
        for key in ("goal_id", "project_id"):
            if key in expected:
                expected[key] = UUID(expected[key])
        for key in ("goal_type", "status"):
            if key in expected:
                expected[key] = expected[key].strip().lower()
        for key in ("title", "summary"):
            if key in expected:
                expected[key] = expected[key].strip()
        if "external_ref" in expected:
            expected["external_ref"] = (
                expected["external_ref"].strip() if expected["external_ref"] else None
            )
        if "target_date" in expected:
            expected["target_date"] = TypeAdapter(date).validate_python(expected["target_date"])
        if "attributes" in expected:
            expected["attributes"] = validate_goal_attributes(
                goal.goal_type, expected["attributes"]
            )
        for key in ("external_ref", "target_date"):
            if fields.get("clear_" + key):
                expected[key] = None
    except ValueError:
        raise invalid from None
    if (
        payload.get("error") is not None
        or any(
            key not in goal.model_fields_set or getattr(goal, key) != value
            for key, value in expected.items()
        )
        or "links" not in goal.model_fields_set
        or any(link.goal_id != goal.goal_id for link in goal.links)
        or len({link.link_id for link in goal.links}) != len(goal.links)
    ):
        raise invalid
    return {"data": payload["data"]}


def checked_link(call: Callable[..., JsonObject], **fields: Any) -> JsonObject:
    payload = call(**fields)
    invalid = LabTrackerAPIError("Could not verify the goal link.", code="invalid_response")
    try:
        link = GoalLink.model_validate(payload.get("data"))
        goal_id, entity_id = UUID(fields["goal_id"]), UUID(fields["entity_id"])
    except ValueError:
        raise invalid from None
    status = fields.get("link_status")
    if (
        payload.get("error") is not None
        or link.goal_id != goal_id
        or link.target.entity_id != entity_id
        or link.target.entity_type != fields["entity_type"]
        or link.relation != fields["relation"]
        or link.slot != ((fields.get("slot") or "").strip() or None)
        or "link_status" not in link.model_fields_set
        or (status is not None and link.link_status != status.strip().lower())
    ):
        raise invalid
    return {"data": payload["data"]}


def goal_recovery(result: JsonObject, **scope: str) -> JsonObject:
    error = result.get("error") or {}
    if (
        error.get("code") in {UNAVAILABLE_CODE, "invalid_response"}
        or error.get("status_code", 0) >= 500
    ):
        result["next_action"] = next_action(
            "lab_tracker_get_goal" if "goal_id" in scope else "lab_tracker_list_goals",
            "The change may already be saved. Check the original goal or project before retrying.",
            arguments=scope,
        )
    return result
