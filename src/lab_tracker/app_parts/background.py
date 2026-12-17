"""Run synchronous work within the lifetime of the app's resources."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")


async def run_background_tick(func: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    # Cancelling the await cannot stop a running thread. Let it return its
    # connection before shutdown releases the process lock and database pool.
    tick = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(tick)
    except asyncio.CancelledError:
        await asyncio.gather(tick, return_exceptions=True)
        raise
