"""In-process draft requests, context setup and background work."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import UUID

from fastapi.testclient import TestClient

from lab_tracker.api import LabTrackerAPI
from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.db_models import NoteModel, QuestionModel
from lab_tracker.models import (
    Note,
)
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository


@contextmanager
def request_api(client: TestClient) -> Iterator[LabTrackerAPI]:
    """Yield a request-scoped API bound to a fresh session.

    Lets a test invoke service methods in-process with an arbitrary actor --
    the only way to exercise a SYSTEM (automation) principal, since no bearer
    token ever mints one.
    """
    session = client.app.state.db_session_factory()
    try:
        repository = SQLAlchemyLabTrackerRepository(session)
        yield client.app.state.lab_tracker_api.for_request(repository)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def process_next_background_run(client: TestClient):
    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
            surface="background",
        )
        return api.process_next_graph_draft_batch_run(
            draft_client_factory=client.app.state.graph_draft_client_factory,
            app_settings=client.app.state.settings,
            actor=system_auth_context(),
        )


def api_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def create_context_question(
    client: TestClient,
    headers: dict[str, str],
    *,
    project_id: str,
    text: str,
    status: str = "active",
) -> dict[str, str]:
    response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": text,
            "question_type": "descriptive",
            "status": status,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def load_notes(client: TestClient, note_ids: list[str]) -> list[Note]:
    with request_api(client) as api:
        return [api.get_note(UUID(note_id)) for note_id in note_ids]


def set_note_created_at(
    client: TestClient,
    note_id: str,
    created_at: datetime,
) -> None:
    session = client.app.state.db_session_factory()
    try:
        row = session.get(NoteModel, note_id)
        assert row is not None
        row.created_at = created_at
        row.updated_at = created_at
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def set_question_timestamps(
    client: TestClient,
    question_id: str,
    *,
    created_at: datetime,
    updated_at: datetime,
) -> None:
    session = client.app.state.db_session_factory()
    try:
        row = session.get(QuestionModel, question_id)
        assert row is not None
        row.created_at = created_at
        row.updated_at = updated_at
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def batch_packet(client: TestClient, note_ids: list[str], **kwargs) -> dict:
    batch_notes = load_notes(client, note_ids)
    with request_api(client) as api:
        return api.build_batch_graph_context(batch_notes, **kwargs)
