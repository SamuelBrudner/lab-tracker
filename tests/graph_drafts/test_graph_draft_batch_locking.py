"""Project settings and reviewer work use independent transaction locks."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from typing import cast
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.postgres import backend_pid, wait_until_blocked


class _RecordingSession:
    class dialect:
        name = "postgresql"

    def __init__(self):
        self.keys = []

    def get_bind(self):
        return self

    def execute(self, statement, parameters):
        self.keys.append(tuple(parameters.values()))

    def expire_all(self):
        pass


def _lock(repository, project, reviewer):
    if reviewer is None:
        repository.lock_graph_draft_batch_settings(project)
    else:
        repository.lock_graph_draft_batch_reviewer(project, review_assignee_user_id=reviewer)


def test_settings_and_reviewer_locks_are_stable_and_separate_across_projects():
    session = _RecordingSession()
    repository = SQLAlchemyLabTrackerRepository(cast(Session, session))
    scopes = [
        (project, reviewer)
        for project in (UUID(int=1), UUID(int=2))
        for reviewer in (None, UUID(int=3), UUID(int=4))
    ]
    for project, reviewer in scopes * 2:
        _lock(repository, project, reviewer)

    first = session.keys[: len(scopes)]
    assert len(set(first)) == len(scopes)
    assert session.keys == first * 2


@pytest.mark.postgres
@pytest.mark.parametrize("reviewer", [None, UUID(int=3)], ids=["settings", "reviewer"])
def test_only_the_same_batch_scope_waits_for_a_transaction(postgres_client, reviewer):
    factory = postgres_client.app.state.db_session_factory
    project = UUID(int=1)
    other_project = UUID(int=2)
    worker_pid = Queue()

    def compete():
        with factory() as session:
            repository = SQLAlchemyLabTrackerRepository(session)
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
            # All of these must succeed while the first transaction still holds its lock.
            _lock(repository, other_project, reviewer)
            _lock(repository, project, UUID(int=4))
            _lock(repository, project, None if reviewer else UUID(int=3))
            worker_pid.put(backend_pid(repository))
            _lock(repository, project, reviewer)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory() as owner:
            repository = SQLAlchemyLabTrackerRepository(owner)
            _lock(repository, project, reviewer)
            contender = pool.submit(compete)
            wait_until_blocked(
                postgres_client,
                blocked_pid=worker_pid.get(timeout=8),
                expected_blocker_pid=backend_pid(repository),
            )
        contender.result(timeout=10)
