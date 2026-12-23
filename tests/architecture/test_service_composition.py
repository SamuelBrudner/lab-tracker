from __future__ import annotations

from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from lab_tracker.api import LabTrackerAPI
from lab_tracker.db import Base
from lab_tracker.services import (
    AnalysisService,
    BatchSchedulingCoordinator,
    ClaimService,
    DatasetService,
    GraphDraftGenerationCoordinator,
    GraphDraftRecords,
    GraphDraftReviewCoordinator,
    GraphDraftService,
    NoteService,
    ProjectAuthorizationPolicy,
    ProjectService,
    QuestionService,
    ServiceContext,
    SessionService,
    TransactionalDraftCommitCoordinator,
    VisualizationService,
)
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.accounts import make_actor
from tests.support.api import register_test_resources
from tests.support.database import create_test_engine

SERVICE_TYPES = (
    ProjectService,
    QuestionService,
    DatasetService,
    SessionService,
    NoteService,
    AnalysisService,
    ClaimService,
    VisualizationService,
    GraphDraftRecords,
    GraphDraftGenerationCoordinator,
    GraphDraftReviewCoordinator,
    TransactionalDraftCommitCoordinator,
    BatchSchedulingCoordinator,
    GraphDraftService,
)


def _repository() -> SQLAlchemyLabTrackerRepository:
    engine = create_test_engine(
        "sqlite+pysqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        future=True,
    )
    session = session_factory()
    register_test_resources(engine, session)
    return SQLAlchemyLabTrackerRepository(session)


def test_api_no_longer_subclasses_service_classes() -> None:
    assert all(not issubclass(LabTrackerAPI, service_type) for service_type in SERVICE_TYPES)


def test_project_service_can_run_without_api_facade() -> None:
    context = ServiceContext(repository=_repository())
    authorization = ProjectAuthorizationPolicy(context)
    service = ProjectService(context, authorization=authorization)
    project = service.create_project("Standalone service", actor=make_actor())

    assert service.get_project(project.project_id).name == "Standalone service"
