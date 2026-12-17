from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from lab_tracker.api import LabTrackerAPI
from lab_tracker.auth import AuthContext, Role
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
from tests.support.api import register_test_resources, repository_backed_api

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


def _actor() -> AuthContext:
    return AuthContext(user_id=uuid4(), role=Role.ADMIN)


def _repository() -> SQLAlchemyLabTrackerRepository:
    engine = create_engine(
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
    repository = SQLAlchemyLabTrackerRepository(session)
    repository._test_resources = (engine, session)  # type: ignore[attr-defined]
    register_test_resources(engine, session)
    return repository


def test_api_no_longer_subclasses_service_classes() -> None:
    assert all(not issubclass(LabTrackerAPI, service_type) for service_type in SERVICE_TYPES)


def test_graph_commit_checks_access_and_rolls_back_a_late_note_conflict(
    client, admin_auth_headers, scoped_project_member
):
    from tests.support.drafts import upload_image_note as _image_note
    from tests.support.drafts_patches import draft_patch as _draft_patch
    from tests.support.drafts_providers import FakeDraftClient

    owner = admin_auth_headers
    viewer = scoped_project_member.member_headers
    project = scoped_project_member.visible_project_id
    source = _image_note(client, owner, project)
    existing = client.post(
        "/notes",
        json={"project_id": project, "raw_content": "Original", "client_capture_id": "taken"},
        headers=owner,
    )
    assert existing.status_code == 201
    # The second write needs the newly created question and conflicts with
    # a capture key already in use. Neither write should survive that failure.
    patch = _draft_patch(project)
    note = patch["operations"][1]
    note["payload_json"] = json.dumps(
        {**json.loads(note["payload_json"]), "client_capture_id": "taken"}
    )
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(patch)
    draft = client.post(f"/notes/{source}/graph-drafts", headers=owner).json()["data"]
    assert draft["status"] == "ready"
    url = "/graph-drafts/" + draft["change_set_id"]

    def records():
        def read(path):
            response = client.get(path, params={"project_id": project}, headers=viewer)
            assert response.status_code == 200, response.text
            return response.json()["data"]

        return read("/questions"), read("/notes")

    before = records()
    assert client.post(url + "/accept-all", headers=viewer).status_code == 403
    accepted = client.post(url + "/accept-all", headers=owner)
    assert accepted.status_code == 200, accepted.text

    def commit(headers):
        return client.post(url + "/commit", json={"message": "Review"}, headers=headers)

    assert commit(viewer).status_code == 403
    assert records() == before
    conflict = commit(owner)
    assert conflict.status_code == 409, conflict.text
    assert records() == before
    saved = client.get(url, headers=owner).json()["data"]
    assert saved["status"] == "ready"
    assert saved["operations"] == accepted.json()["data"]["operations"]

    second = saved["operations"][1]
    corrected = client.patch(
        url + "/operations/" + second["operation_id"],
        json={"payload": {**second["payload"], "client_capture_id": "free"}, "status": "accepted"},
        headers=owner,
    )
    assert corrected.status_code == 200, corrected.text
    committed = commit(owner)
    assert committed.status_code == 200, committed.text
    questions, notes = records()
    (question,) = questions
    (added,) = [row for row in notes if row["client_capture_id"] == "free"]
    assert added["targets"] == [{"entity_type": "question", "entity_id": question["question_id"]}]
    assert len(notes) == len(before[1]) + 1


def test_project_service_can_run_without_api_facade() -> None:
    context = ServiceContext(repository=_repository())
    authorization = ProjectAuthorizationPolicy(context)
    service = ProjectService(context, authorization=authorization)
    project = service.create_project("Standalone service", actor=_actor())

    assert service.get_project(project.project_id).name == "Standalone service"


def test_api_update_is_visible_on_the_next_read() -> None:
    api = repository_backed_api()
    actor = _actor()

    project = api.create_project("Facade project", actor=actor)
    updated = api.update_project(project.project_id, name="Delegated project", actor=actor)

    assert updated.name == "Delegated project"
    assert api.get_project(project.project_id).name == "Delegated project"
