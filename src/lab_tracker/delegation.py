"""Typed method forwarding for request-scoped services."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Concatenate, Generic, ParamSpec, TypeVar

Owner = TypeVar("Owner")
Service = TypeVar("Service")
P = ParamSpec("P")
Result = TypeVar("Result")


class Delegate(Generic[Owner]):
    """Keep the service signature while resolving its instance on each call."""

    def __call__(
        self,
        service: Callable[[Owner], Service],
        method: Callable[Concatenate[Service, P], Result],
    ) -> Callable[Concatenate[Owner, P], Result]:
        @wraps(method)
        def call(owner: Owner, /, *args: P.args, **kwargs: P.kwargs) -> Result:
            bound: Callable[P, Result] = getattr(service(owner), method.__name__)
            return bound(*args, **kwargs)

        return call
