"""Shared helpers for LabTrackerAPI and its per-domain mixins."""

from __future__ import annotations

import time
from collections.abc import Callable
from functools import wraps
from inspect import signature
from typing import TYPE_CHECKING, Concatenate, ParamSpec, TypeVar, cast
from uuid import UUID

from lab_tracker.delegation import Delegate
from lab_tracker.models import UsageEventResourceType, UsageEventVerb

if TYPE_CHECKING:
    from lab_tracker.api import LabTrackerAPI
    from lab_tracker.auth import AuthContext

Service = TypeVar("Service")
P = ParamSpec("P")
Result = TypeVar("Result")

expose = Delegate["LabTrackerAPI"]()


def tracked(
    service: Callable[[LabTrackerAPI], Service],
    method: Callable[Concatenate[Service, P], Result],
    *,
    verb: UsageEventVerb,
    resource_type: UsageEventResourceType,
    resource_id_arg: str | None = None,
    resource_id_attr: str | None = None,
    project_id_attr: str | None = "project_id",
    suppress_opaque_target_not_found: bool = False,
) -> Callable[Concatenate[LabTrackerAPI, P], Result]:
    """Record one usage event at the API boundary, including failed calls.

    An argument can identify the target even on failure. For new records
    only the result has an ID. Resolve the argument position once at import.
    """
    invoke = expose(service, method)
    parameters = list(signature(method).parameters)[1:]
    position = parameters.index(resource_id_arg) if resource_id_arg else None

    @wraps(method)
    def call(api: LabTrackerAPI, /, *args: P.args, **kwargs: P.kwargs) -> Result:
        resource_id = None
        if position is not None and resource_id_arg is not None:
            value = args[position] if position < len(args) else kwargs.get(resource_id_arg)
            if isinstance(value, UUID):
                resource_id = value
        return api._with_usage_event(
            lambda: invoke(api, *args, **kwargs),
            verb=verb,
            resource_type=resource_type,
            actor=cast("AuthContext | None", kwargs.get("actor")),
            resource_id=resource_id,
            project_id=resource_id
            if resource_type == UsageEventResourceType.PROJECT and project_id_attr
            else None,
            resource_id_attr=resource_id_attr or resource_id_arg,
            project_id_attr=project_id_attr,
            suppress_opaque_target_not_found=suppress_opaque_target_not_found,
        )

    return call


def _elapsed_ms(start: float) -> int:
    return max(0, round((time.perf_counter() - start) * 1000))


def _uuid_attr(value: object, attr: str | None) -> UUID | None:
    if attr is None:
        return None
    candidate = getattr(value, attr, None)
    return candidate if isinstance(candidate, UUID) else None
