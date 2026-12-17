"""Shared SQL scope for goal listings and graph projections."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.sql.elements import ColumnElement

from lab_tracker.db_models import (
    AnalysisModel,
    ClaimModel,
    DatasetModel,
    GoalLinkModel,
    GoalModel,
    NoteModel,
    QuestionModel,
    SessionModel,
    VisualizationModel,
)
from lab_tracker.models import EntityType


def goal_node_in_projects(project_ids: set[UUID]) -> ColumnElement[bool]:
    """Match a graph node by its owning project, excluding direct project links."""
    targets = (
        (EntityType.QUESTION, QuestionModel.question_id, QuestionModel.project_id),
        (EntityType.NOTE, NoteModel.note_id, NoteModel.project_id),
        (EntityType.SESSION, SessionModel.session_id, SessionModel.project_id),
        (EntityType.DATASET, DatasetModel.dataset_id, DatasetModel.project_id),
        (EntityType.ANALYSIS, AnalysisModel.analysis_id, AnalysisModel.project_id),
        (EntityType.CLAIM, ClaimModel.claim_id, ClaimModel.project_id),
    )
    return or_(
        *(
            and_(
                GoalLinkModel.entity_type == kind,
                select(1).where(key == GoalLinkModel.entity_id, owner.in_(project_ids)).exists(),
            )
            for kind, key, owner in targets
        ),
        and_(
            GoalLinkModel.entity_type == EntityType.VISUALIZATION,
            select(1)
            .select_from(VisualizationModel)
            .join(AnalysisModel, AnalysisModel.analysis_id == VisualizationModel.analysis_id)
            .where(
                VisualizationModel.viz_id == GoalLinkModel.entity_id,
                AnalysisModel.project_id.in_(project_ids),
            )
            .exists(),
        ),
    )


def _link_in_projects(project_ids: set[UUID]) -> ColumnElement[bool]:
    return or_(
        and_(
            GoalLinkModel.entity_type == EntityType.PROJECT,
            GoalLinkModel.entity_id.in_(project_ids),
        ),
        goal_node_in_projects(project_ids),
    )


def goal_project_scope(
    project_ids: set[UUID], *, accessible_project_ids: set[UUID] | None = None
) -> ColumnElement[bool]:
    """A shared goal reaches every linked project, but requires access to all of them."""
    links = select(GoalLinkModel.goal_id).correlate(None)
    shared = and_(
        GoalModel.project_id.is_(None),
        GoalModel.goal_id.in_(links.where(_link_in_projects(project_ids))),
    )
    if accessible_project_ids is not None:
        inaccessible = links.where(~_link_in_projects(accessible_project_ids))
        shared = and_(shared, GoalModel.goal_id.not_in(inaccessible))
    return or_(GoalModel.project_id.in_(project_ids), shared)
