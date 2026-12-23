"""Synchronize concurrent transactions on actual PostgreSQL lock waits."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, Lock
from time import monotonic
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository


def backend_pid(repository: SQLAlchemyLabTrackerRepository) -> int:
    value = repository._session.scalar(text("SELECT pg_backend_pid()"))  # noqa: SLF001
    assert value is not None
    return int(value)


def blocking_pids(client: TestClient, blocked_pid: int) -> list[int]:
    with client.app.state.db_engine.connect() as connection:
        result = connection.scalar(
            text("SELECT pg_blocking_pids(:blocked_pid)"),
            {"blocked_pid": blocked_pid},
        )
    return [int(value) for value in result or []]


def wait_until_blocked(
    client: TestClient,
    *,
    blocked_pid: int,
    expected_blocker_pid: int,
) -> None:
    deadline = monotonic() + 10
    poll_interval = Event()
    while monotonic() < deadline:
        if expected_blocker_pid in blocking_pids(client, blocked_pid):
            return
        poll_interval.wait(timeout=0.01)
    pytest.fail(
        f"Backend {blocked_pid} was not blocked by {expected_blocker_pid} before the deadline."
    )


def race_project_writes(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    first: Callable[[], Any],
    second: Callable[[], Any],
) -> tuple[Any, Any]:
    """Run ``first`` holding the project reference lock, then ``second`` behind it."""

    original_lock = SQLAlchemyLabTrackerRepository.lock_project_references
    state_lock = Lock()
    first_locked = Event()
    second_entered = Event()
    release_first = Event()
    call_count = 0
    backend_pids: dict[int, int] = {}

    def coordinated_lock(repository: SQLAlchemyLabTrackerRepository, project_id: UUID) -> None:
        nonlocal call_count
        with state_lock:
            call_index = call_count
            call_count += 1
            if call_index < 2:
                backend_pids[call_index] = backend_pid(repository)
        if call_index == 0:
            original_lock(repository, project_id)
            first_locked.set()
            if not release_first.wait(timeout=20):
                raise RuntimeError("Timed out holding the first reference lock.")
            return
        if call_index == 1:
            second_entered.set()
        original_lock(repository, project_id)

    monkeypatch.setattr(
        SQLAlchemyLabTrackerRepository,
        "lock_project_references",
        coordinated_lock,
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future: Future[Any] = executor.submit(first)
        assert first_locked.wait(timeout=10)
        second_future: Future[Any] = executor.submit(second)
        try:
            assert second_entered.wait(timeout=10)
            assert backend_pids[0] != backend_pids[1]
            wait_until_blocked(
                client,
                blocked_pid=backend_pids[1],
                expected_blocker_pid=backend_pids[0],
            )
        finally:
            release_first.set()
        return first_future.result(timeout=20), second_future.result(timeout=20)


@dataclass(slots=True)
class OneSlotState:
    first_connection_released: Event = field(default_factory=Event)
    first_session_closed: Event = field(default_factory=Event)
    second_connection_acquired: Event = field(default_factory=Event)
    lock: Lock = field(default_factory=Lock)
    checkout_attempts: int = 0
    connection_checkins: int = 0
    factory_calls: int = 0
    closed_session_indexes: list[int] = field(default_factory=list)


@contextmanager
def one_slot_request_factory(
    client: TestClient,
) -> Iterator[OneSlotState]:
    """Replace request sessions with one real PostgreSQL pool slot."""

    state = OneSlotState()
    original_factory = client.app.state.db_session_factory

    class _OneSlotSignalingPool(QueuePool):
        def _do_get(self):
            with state.lock:
                state.checkout_attempts += 1
                attempt = state.checkout_attempts
            connection = super()._do_get()
            if attempt == 2:
                assert state.first_connection_released.is_set()
                state.second_connection_acquired.set()
            return connection

    bounded_engine = create_engine(
        client.app.state.settings.database_url,
        future=True,
        pool_pre_ping=True,
        poolclass=_OneSlotSignalingPool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=5.0,
    )
    bounded_factory = sessionmaker(
        bind=bounded_engine,
        autoflush=False,
        autocommit=False,
        future=True,
    )

    @event.listens_for(bounded_engine, "checkin")
    def record_connection_release(*_args: object) -> None:
        with state.lock:
            state.connection_checkins += 1
            checkin = state.connection_checkins
        if checkin == 1:
            state.first_connection_released.set()

    def tracking_session_factory():
        with state.lock:
            state.factory_calls += 1
            session_index = state.factory_calls
        session = bounded_factory()
        original_close = session.close

        def tracked_close() -> None:
            try:
                original_close()
            finally:
                with state.lock:
                    state.closed_session_indexes.append(session_index)
                if session_index == 1:
                    state.first_session_closed.set()

        session.close = tracked_close
        return session

    client.app.state.db_session_factory = tracking_session_factory
    try:
        yield state
    finally:
        client.app.state.db_session_factory = original_factory
        bounded_engine.dispose()
