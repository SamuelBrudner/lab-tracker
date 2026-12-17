"""Usage on the public LabTrackerAPI."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from lab_tracker.api_parts._base import expose
from lab_tracker.repository import LabTrackerRepository
from lab_tracker.services import ServiceContext


class UsageApiMixin:
    if TYPE_CHECKING:
        _service_context: ServiceContext

    def review_engagement(self, project_id: UUID, since: datetime) -> dict[str, Any]:
        repository = self._service_context.active_repository()
        return repository.graph_change_sets.review_engagement(project_id, since)

    query_usage_events = expose(
        lambda api: api._service_context.active_repository(),
        LabTrackerRepository.query_usage_events,
    )

    page_usage_events = expose(
        lambda api: api._service_context.active_repository(), LabTrackerRepository.page_usage_events
    )

    usage_event_summary = expose(
        lambda api: api._service_context.active_repository(),
        LabTrackerRepository.usage_event_summary,
    )

    rollup_usage_events_before = expose(
        lambda api: api._service_context.active_repository(),
        LabTrackerRepository.rollup_usage_events_before,
    )
