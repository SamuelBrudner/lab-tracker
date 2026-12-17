"""Project coverage shared by user exports and membership handoffs."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from itertools import chain
from typing import Protocol
from uuid import UUID

from lab_tracker.errors import NotFoundError
from lab_tracker.models import RecordExportRecords
from lab_tracker.repository import LabTrackerRepository


class _ProjectRecord(Protocol):
    project_id: UUID
    created_at: datetime
    updated_at: datetime


def record_watermarks(
    records: RecordExportRecords, repository: LabTrackerRepository
) -> dict[UUID, datetime]:
    """Return each project in an export and its latest record change."""

    changes: dict[UUID, datetime] = {}

    def include(project_id: UUID, changed_at: datetime) -> None:
        changes[project_id] = max(changes.get(project_id, changed_at), changed_at)

    direct: Iterable[_ProjectRecord] = chain(
        records.questions,
        records.experiments,
        records.datasets,
        records.notes,
        records.analyses,
        records.claims,
        records.exploration_nodes,
    )
    for item in direct:
        include(item.project_id, max(item.created_at, item.updated_at))
    for session in records.sessions:
        include(session.project_id, session.updated_at)

    # An author can own a link or figure without owning either parent.
    claim_projects = {claim.claim_id: claim.project_id for claim in records.claims}
    for edge in records.claim_edges:
        if edge.claim_id not in claim_projects:
            claim = repository.claims.get(edge.claim_id)
            if claim is None:
                raise NotFoundError("Claim does not exist.")
            claim_projects[edge.claim_id] = claim.project_id
        include(claim_projects[edge.claim_id], edge.reassigned_at or edge.created_at)
    analysis_projects = {analysis.analysis_id: analysis.project_id for analysis in records.analyses}
    for figure in records.visualizations:
        if figure.analysis_id not in analysis_projects:
            analysis = repository.analyses.get(figure.analysis_id)
            if analysis is None:
                raise NotFoundError("Analysis does not exist.")
            analysis_projects[figure.analysis_id] = analysis.project_id
        include(analysis_projects[figure.analysis_id], max(figure.created_at, figure.updated_at))
    return changes
