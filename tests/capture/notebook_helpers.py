"""A small IPython shell and inline plotting backend for capture tests."""

from __future__ import annotations

import base64
import types
from pathlib import Path
from typing import Any

PNG_A = b"\x89PNG\r\n\x1a\n" + b"figure-a"
PNG_B = b"\x89PNG\r\n\x1a\n" + b"figure-b"


class FakeFigure:
    """Stands in for matplotlib.figure.Figure: displays as PNG, saves to a path."""

    def __init__(self, png: bytes = PNG_A) -> None:
        self.png = png

    def savefig(self, fname: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        if isinstance(fname, (str, Path)):
            Path(fname).write_bytes(self.png)
        else:
            fname.write(self.png)


class FakeDisplayFormatter:
    """IPython's DisplayFormatter.format contract: (format_dict, metadata_dict)."""

    def format(self, obj: Any, include: Any = None, exclude: Any = None) -> Any:  # noqa: ARG002
        data: dict[str, Any] = {"text/plain": repr(obj)}
        if isinstance(obj, FakeFigure):
            data["image/png"] = base64.b64encode(obj.png).decode("ascii")
        return data, {}


class FakeEvents:
    """IPython's EventManager: ordered callbacks, triggered over a copy."""

    def __init__(self) -> None:
        self.callbacks: dict[str, list[Any]] = {
            name: [] for name in ("pre_execute", "pre_run_cell", "post_execute", "post_run_cell")
        }

    def register(self, event: str, function: Any) -> None:
        if function not in self.callbacks[event]:
            self.callbacks[event].append(function)

    def unregister(self, event: str, function: Any) -> None:
        self.callbacks[event].remove(function)

    def trigger(self, event: str, *args: Any) -> None:
        for callback in self.callbacks[event][:]:
            callback(*args)


class FakeShell:
    """Just enough of an InteractiveShell to run cells that display figures."""

    def __init__(self) -> None:
        self.display_formatter = FakeDisplayFormatter()
        self.events = FakeEvents()
        self.user_ns: dict[str, Any] = {}
        self.execution_count = 1
        self.shown: list[dict[str, Any]] = []

    def display(self, obj: Any) -> None:
        data, _metadata = self.display_formatter.format(obj)
        self.shown.append(data)

    def run_cell(self, source: str, body: Any = None, *, cell_id: str | None = None) -> Any:
        info = types.SimpleNamespace(raw_cell=source, cell_id=cell_id, silent=False)
        result = types.SimpleNamespace(execution_count=self.execution_count, info=info)
        self.execution_count += 1
        self.events.trigger("pre_execute")
        self.events.trigger("pre_run_cell", info)
        try:
            if body is not None:
                body(self)
        finally:
            self.events.trigger("post_execute")
            self.events.trigger("post_run_cell", result)
        return result


def _flush_figures_for(shell: FakeShell, figures: list[FakeFigure]) -> Any:
    """matplotlib-inline's flush_figures: display then forget the open figures."""

    def flush_figures() -> None:
        for fig in figures:
            shell.display(fig)
        figures.clear()

    return flush_figures


def plotting_cell(figures: list[FakeFigure], *, also_display: FakeFigure | None = None) -> Any:
    def body(shell: FakeShell) -> None:
        # Like `import matplotlib.pyplot` under the inline backend: flush_figures
        # is registered on post_execute during the first plotting cell, after
        # autotrack's own hooks.
        shell.events.register("post_execute", _flush_figures_for(shell, figures))
        if also_display is not None:
            shell.display(also_display)

    return body
