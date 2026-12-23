"""Nextflow trace-file parsing for ``lt pipeline nextflow --trace trace.txt``.

Nextflow's trace report (``-with-trace`` or ``trace.enabled = true``) is a
tab-separated file with one row per task attempt. The default columns are
``task_id hash native_id name status exit submit duration realtime %cpu
peak_rss peak_vmem rchar wchar``; any subset in any order is accepted, and the
parser only needs ``name`` and ``status``. It summarizes task outcomes per
process (``COMPLETED``, ``CACHED``, ``FAILED``, ``ABORTED``), names the tasks
whose last attempt failed, and reads the run's first ``submit`` and last
``complete`` times when those columns are present.

The trace does not list published files: pass the ``publishDir`` (or specific
files) with ``--output`` so the run's outputs are recorded as pointers.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lab_tracker_client.pipeline_capture import PipelineRun, run_instant

FAILED_STATES = frozenset({"FAILED", "ABORTED"})
SUCCESS_STATES = frozenset({"COMPLETED", "CACHED"})
MAX_DETAIL_PROCESSES = 40
MAX_FAILED_TASKS_LISTED = 20


def _time_bound(current: str | None, value: str, *, latest: bool) -> str | None:
    """Compare instants, keeping the trace's original spelling for display."""

    if not value or value == "-":
        return current
    if not current:
        return value
    previous, candidate = run_instant(current), run_instant(value)
    if candidate is None:
        return current
    if previous is None or (candidate > previous if latest else candidate < previous):
        return value
    return current


@dataclass(frozen=True, slots=True)
class NextflowTask:
    """One task attempt (trace row)."""

    name: str
    process: str
    status: str
    task_id: str = ""
    exit: str = ""
    submit: str = ""
    complete: str = ""
    attempt: int | None = None

    @property
    def identity(self) -> tuple[str, str]:
        # Different processes may use the very same sample name as a label.
        return self.process, self.name


def _record_attempt(
    latest: dict[tuple[str, str], NextflowTask], task: NextflowTask
) -> None:
    """Honor explicit retry numbers, otherwise keep the last trace row."""

    prior = latest.get(task.identity)
    if (
        prior is not None
        and prior.attempt is not None
        and task.attempt is not None
        and prior.attempt > task.attempt
    ):
        return
    latest[task.identity] = task


@dataclass
class NextflowTrace:
    """Summary of a trace file."""

    tasks: list[NextflowTask] = field(default_factory=list)

    @property
    def last_attempts(self) -> dict[tuple[str, str], NextflowTask]:
        """The final attempt of each named task within its process."""

        latest: dict[tuple[str, str], NextflowTask] = {}
        for task in self.tasks:
            _record_attempt(latest, task)
        return latest

    @property
    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for task in self.last_attempts.values():
            counts[task.status] = counts.get(task.status, 0) + 1
        return counts

    @property
    def failed_tasks(self) -> list[NextflowTask]:
        return [task for task in self.last_attempts.values() if task.status in FAILED_STATES]

    @property
    def started_at(self) -> str | None:
        first = None
        for task in self.tasks:
            first = _time_bound(first, task.submit, latest=False)
        return first

    @property
    def ended_at(self) -> str | None:
        last = None
        for task in self.tasks:
            last = _time_bound(last, task.complete, latest=True)
        return last

    def derived_status(self) -> str:
        """``error`` if any task's last attempt failed, ``success`` if any ran, else unknown.

        A workflow using ``errorStrategy 'ignore'`` can succeed despite failed
        tasks, so the caller's explicit status (``workflow.success``) wins.
        """

        if not self.tasks:
            return "unknown"
        return "error" if self.failed_tasks else "success"


def parse_trace(text: str) -> NextflowTrace:
    """Parse a Nextflow trace TSV (header row required)."""

    return NextflowTrace(list(_tasks(io.StringIO(text))))


def _tasks(lines: Iterable[str]) -> Iterator[NextflowTask]:
    reader = csv.DictReader(lines, delimiter="\t")
    reader.fieldnames = [name.strip().lower() for name in reader.fieldnames or []]
    if not {"name", "status"}.issubset(reader.fieldnames):
        raise ValueError("a Nextflow trace needs at least the 'name' and 'status' columns")
    for row in reader:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        try:
            attempt = int(row.get("attempt") or "")
        except ValueError:
            attempt = None
        yield NextflowTask(
            attempt=attempt,
            name=name,
            process=(row.get("process") or "").strip() or name.split(" (", 1)[0],
            status=(row.get("status") or "").strip().upper(),
            task_id=(row.get("task_id") or "").strip(),
            exit=(row.get("exit") or "").strip(),
            submit=(row.get("submit") or "").strip(),
            complete=(row.get("complete") or "").strip(),
        )


def _file_tasks(path: str | Path) -> Iterator[NextflowTask]:
    with Path(path).expanduser().open(encoding="utf-8", errors="replace", newline="") as handle:
        yield from _tasks(handle)


def read_trace(path: str | Path) -> NextflowTrace:
    """Read all attempts, including ones superseded by later retries."""

    return NextflowTrace(list(_file_tasks(path)))


def trace_details(trace: NextflowTrace, *, retried: int = 0) -> list[str]:
    """Markdown lines summarizing the trace per process (bounded)."""

    per_process: dict[str, dict[str, int]] = {}
    latest = trace.last_attempts
    for task in latest.values():
        counts = per_process.setdefault(task.process, {})
        counts[task.status] = counts.get(task.status, 0) + 1
    totals = ", ".join(
        f"{count} {state.lower()}" for state, count in sorted(trace.status_counts.items())
    )
    lines = [f"- Tasks: {len(latest)} ({totals or 'none'})"]
    retried += len(trace.tasks) - len(latest)
    if retried:
        lines.append(f"- Retried attempts: {retried}")
    for process, counts in sorted(per_process.items())[:MAX_DETAIL_PROCESSES]:
        summary = ", ".join(f"{count} {state.lower()}" for state, count in sorted(counts.items()))
        lines.append(f"- Process `{process}`: {summary}")
    if len(per_process) > MAX_DETAIL_PROCESSES:
        lines.append(f"- … and {len(per_process) - MAX_DETAIL_PROCESSES} more processes")
    failed = trace.failed_tasks
    for task in failed[:MAX_FAILED_TASKS_LISTED]:
        exit_code = f", exit {task.exit}" if task.exit and task.exit != "-" else ""
        lines.append(f"- Failed task `{task.name}` ({task.status.lower()}{exit_code})")
    if len(failed) > MAX_FAILED_TASKS_LISTED:
        lines.append(f"- … and {len(failed) - MAX_FAILED_TASKS_LISTED} more failed tasks")
    return lines


def pipeline_run_from_trace(
    trace_path: str | Path,
    *,
    status: str | None = None,
    run_id: str | None = None,
    inputs: Sequence[str | Mapping[str, Any]] = (),
    outputs: Sequence[str | Mapping[str, Any]] = (),
    logs: Sequence[str | Path] = (),
    label: str | None = None,
    summary: str | None = None,
    started_at: str | None = None,
    ended_at: str | None = None,
    tags: Sequence[str] = (),
) -> PipelineRun:
    """A :class:`PipelineRun` for a Nextflow run described by its trace file."""

    # An early failure can still decide the run. Stream every row, retaining
    # only each task's final attempt and the time range across all attempts.
    latest: dict[tuple[str, str], NextflowTask] = {}
    attempts = 0
    first_submit = last_complete = None
    for task in _file_tasks(trace_path):
        _record_attempt(latest, task)
        attempts += 1
        first_submit = _time_bound(first_submit, task.submit, latest=False)
        last_complete = _time_bound(last_complete, task.complete, latest=True)
    trace = NextflowTrace(list(latest.values()))
    counts = trace.status_counts
    metadata: dict[str, str | int | float | bool] = {
        "pipeline_nextflow_task_count": len(latest),
        "pipeline_nextflow_failed_count": len(trace.failed_tasks),
        "pipeline_nextflow_cached_count": counts.get("CACHED", 0),
        "pipeline_nextflow_trace": Path(trace_path).name,
    }
    return PipelineRun(
        engine="nextflow",
        status=status or trace.derived_status(),
        run_id=run_id,
        started_at=started_at or first_submit,
        ended_at=ended_at or last_complete,
        inputs=inputs,
        outputs=outputs,
        logs=logs,
        label=label,
        summary=summary,
        details=trace_details(trace, retried=attempts - len(latest)),
        metadata=metadata,
        tags=tags,
    )


__all__ = [
    "NextflowTask",
    "NextflowTrace",
    "parse_trace",
    "pipeline_run_from_trace",
    "read_trace",
    "trace_details",
]
