"""Session and acquisition-output SQLAlchemy repositories."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession

from lab_tracker.db_models import AcquisitionOutputModel, SessionModel
from lab_tracker.models import AcquisitionOutput, Session
from lab_tracker.sqlalchemy_mappers import (
    acquisition_output_from_model,
    acquisition_output_to_model,
    apply_acquisition_output_to_model,
    apply_session_to_model,
    session_from_model,
    session_to_model,
)

from .common import SQLAlchemyModelRepository, apply_pagination, count_from_statement, uuid_values


class SQLAlchemySessionRepository(SQLAlchemyModelRepository[Session, SessionModel]):
    def __init__(self, session: OrmSession) -> None:
        super().__init__(
            session,
            model_type=SessionModel,
            id_column=SessionModel.session_id,
            entity_id_getter=lambda entity: entity.session_id,
            to_model=session_to_model,
            from_model=session_from_model,
            apply_to_model=apply_session_to_model,
        )

    def update_if_current(self, entity: Session, *, expected_updated_at: datetime) -> bool:
        result = self._session.execute(
            update(SessionModel)
            .where(
                SessionModel.session_id == entity.session_id,
                SessionModel.updated_at == expected_updated_at,
            )
            .values(
                session_type=entity.session_type,
                primary_question_id=entity.primary_question_id,
                status=entity.status,
                ended_at=entity.ended_at,
                origin=entity.origin.value,
                change_set_id=entity.change_set_id,
                origin_provider=entity.origin_provider,
                origin_model=entity.origin_model,
                origin_prompt_version=entity.origin_prompt_version,
                updated_at=entity.updated_at,
            )
        )
        return result.rowcount == 1

    def query(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        session_type: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Session], int]:
        self._session.flush()
        if project_ids is not None and not project_ids:
            return [], 0
        stmt = select(SessionModel)
        count_stmt = select(SessionModel.session_id)
        if project_id is not None:
            stmt = stmt.where(SessionModel.project_id == str(project_id))
            count_stmt = count_stmt.where(SessionModel.project_id == str(project_id))
        if project_ids is not None:
            project_values = uuid_values(project_ids)
            stmt = stmt.where(SessionModel.project_id.in_(project_values))
            count_stmt = count_stmt.where(SessionModel.project_id.in_(project_values))
        if status is not None:
            stmt = stmt.where(SessionModel.status == status)
            count_stmt = count_stmt.where(SessionModel.status == status)
        if session_type is not None:
            stmt = stmt.where(SessionModel.session_type == session_type)
            count_stmt = count_stmt.where(SessionModel.session_type == session_type)
        if created_by is not None:
            stmt = stmt.where(SessionModel.created_by_user_id == created_by)
            count_stmt = count_stmt.where(SessionModel.created_by_user_id == created_by)
        # Sessions filter on started_at — the bench-activity time the briefing is
        # about ("what ran since last meeting") — matching the recent_first order.
        if since is not None:
            stmt = stmt.where(SessionModel.started_at >= since)
            count_stmt = count_stmt.where(SessionModel.started_at >= since)
        if until is not None:
            stmt = stmt.where(SessionModel.started_at < until)
            count_stmt = count_stmt.where(SessionModel.started_at < until)
        if recent_first:
            stmt = stmt.order_by(
                SessionModel.started_at.desc(),
                SessionModel.session_id.desc(),
            )
        else:
            stmt = stmt.order_by(SessionModel.started_at, SessionModel.session_id)
        total = count_from_statement(self._session, count_stmt)
        rows = list(self._session.scalars(apply_pagination(stmt, limit=limit, offset=offset)))
        return [session_from_model(row) for row in rows], total


class SQLAlchemyAcquisitionOutputRepository(
    SQLAlchemyModelRepository[AcquisitionOutput, AcquisitionOutputModel]
):
    def __init__(self, session: OrmSession) -> None:
        super().__init__(
            session,
            model_type=AcquisitionOutputModel,
            id_column=AcquisitionOutputModel.created_at,
            entity_id_getter=lambda entity: entity.output_id,
            to_model=acquisition_output_to_model,
            from_model=acquisition_output_from_model,
            apply_to_model=apply_acquisition_output_to_model,
        )

    def query(
        self,
        *,
        session_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[AcquisitionOutput], int]:
        self._session.flush()
        stmt = select(AcquisitionOutputModel)
        count_stmt = select(AcquisitionOutputModel.output_id)
        if session_id is not None:
            stmt = stmt.where(AcquisitionOutputModel.session_id == str(session_id))
            count_stmt = count_stmt.where(AcquisitionOutputModel.session_id == str(session_id))
        stmt = stmt.order_by(AcquisitionOutputModel.created_at, AcquisitionOutputModel.output_id)
        total = count_from_statement(self._session, count_stmt)
        rows = list(self._session.scalars(apply_pagination(stmt, limit=limit, offset=offset)))
        return [acquisition_output_from_model(row) for row in rows], total
