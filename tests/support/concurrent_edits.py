"""Pause an actual database write while an independent request finishes."""

from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from typing import TypeVar

from sqlalchemy import Engine, event

Result = TypeVar("Result")


@contextmanager
def pending_update(
    engine: Engine, table: str | None, action: Callable[[], Result]
) -> Iterator[Future[Result]]:
    """Hold a table update, or the first write when creating a new record."""
    paused = Event()
    resume = Event()

    def pause(_connection, _cursor, sql, _params, context, _many):
        if paused.is_set():
            return
        if table is None:
            # Include the first reservation, even before a new row exists.
            command = sql.lstrip().upper()
            selected = command.startswith(("UPDATE ", "INSERT ", "DELETE ")) or (
                command.startswith("SELECT ") and " FOR UPDATE" in command
            )
        else:
            selected = context.isupdate and context.compiled.statement.table.name == table
        if selected:
            paused.set()
            if not resume.wait(timeout=15):
                raise TimeoutError(f"Timed out resuming the {table or 'first'} write")

    event.listen(engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(action)
            try:
                assert paused.wait(timeout=10), f"No write reached {table or 'the database'}"
                yield result
            finally:
                resume.set()
    finally:
        event.remove(engine, "before_cursor_execute", pause)
