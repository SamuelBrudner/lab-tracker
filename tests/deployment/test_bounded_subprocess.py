from __future__ import annotations

import ctypes
import errno
import gc
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import pytest

from lab_tracker import bounded_subprocess
from lab_tracker.bounded_subprocess import (
    MAX_PROCESS_DEADLINE_SECONDS,
    BoundedSubprocessExecutor,
    ProcessCleanupError,
    ProcessConsumerError,
    ProcessDeadline,
    ProcessDeadlineExceeded,
    ProcessExecutionError,
    ProcessExecutor,
    ProcessOutputLimitExceeded,
    ProcessUnsupportedPlatformError,
)


class FakeClock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FakePosixProcess:
    pid = 42_137
    stdout = None
    stderr = None

    def __init__(
        self,
        *,
        poll_results: list[int | None | BaseException] | None = None,
        wait_result: int = 0,
        wait_error: BaseException | None = None,
    ) -> None:
        self.returncode: int | None = None
        self.poll_results = list(poll_results or [])
        self.wait_result = wait_result
        self.wait_error = wait_error
        self.poll_calls = 0
        self.wait_timeouts: list[float | None] = []

    def poll(self) -> int | None:
        self.poll_calls += 1
        outcome: int | None | BaseException
        outcome = self.poll_results.pop(0) if self.poll_results else self.returncode
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is not None:
            self.returncode = outcome
        return outcome

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.wait_error is not None:
            raise self.wait_error
        self.returncode = self.wait_result
        return self.wait_result


def _python(source: str) -> tuple[str, ...]:
    return (sys.executable, "-c", source)


def _deadline(seconds: float = 5.0) -> ProcessDeadline:
    return ProcessDeadline.after(seconds)


def _run(
    source: str,
    *,
    stdout_limit: int = 64 * 1024,
    stderr_limit: int = 64 * 1024,
    consumer: Callable[[bytes], None] | None = None,
    deadline: ProcessDeadline | None = None,
) -> bounded_subprocess.ProcessResult:
    return BoundedSubprocessExecutor().run(
        _python(source),
        deadline=deadline or _deadline(),
        stdout_limit_bytes=stdout_limit,
        stderr_limit_bytes=stderr_limit,
        stdout_consumer=consumer,
    )


def _install_process_group_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[BaseException | None],
) -> list[int]:
    pending = list(outcomes)
    calls: list[int] = []

    def fake_kill_process_group(_process_group_id: int, signum: int) -> None:
        calls.append(signum)
        if not pending:
            raise AssertionError("unexpected process-group operation")
        outcome = pending.pop(0)
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(
        bounded_subprocess,
        "_kill_process_group",
        fake_kill_process_group,
    )
    return calls


def _posix_lifecycle(
    process: FakePosixProcess,
) -> bounded_subprocess._PosixProcessLifecycle:
    return bounded_subprocess._PosixProcessLifecycle(  # type: ignore[arg-type]
        process,
        terminate_grace_seconds=0.0,
        kill_grace_seconds=0.0,
    )


@pytest.mark.parametrize(
    "seconds",
    [
        0.0,
        -1.0,
        float("inf"),
        float("-inf"),
        float("nan"),
        MAX_PROCESS_DEADLINE_SECONDS + 0.001,
    ],
)
def test_process_deadline_rejects_invalid_duration(seconds: float) -> None:
    with pytest.raises(ValueError, match="finite, positive"):
        ProcessDeadline.after(seconds)


def test_process_deadline_is_absolute_immutable_and_clamped() -> None:
    clock = FakeClock()
    deadline = ProcessDeadline.after(4.0, clock=clock)

    assert deadline.expires_at == 104.0
    assert deadline.remaining() == 4.0
    clock.value = 102.5
    assert deadline.remaining() == 1.5
    clock.value = 200.0
    assert deadline.remaining() == 0.0
    with pytest.raises(ProcessDeadlineExceeded) as raised:
        deadline.check()
    assert str(raised.value) == "Subprocess execution deadline exceeded."
    with pytest.raises(AttributeError):
        deadline.expires_at = 300.0  # type: ignore[misc]


def test_process_deadline_rejects_nonfinite_clock() -> None:
    with pytest.raises(ValueError, match="clock must be finite"):
        ProcessDeadline.after(1.0, clock=lambda: float("inf"))


def test_executor_satisfies_typed_port_and_exposes_cleanup_bound() -> None:
    executor: ProcessExecutor = BoundedSubprocessExecutor(
        terminate_grace_seconds=0.02,
        kill_grace_seconds=0.03,
    )

    assert isinstance(executor, BoundedSubprocessExecutor)
    assert executor.maximum_cleanup_seconds == pytest.approx(0.10)


def test_capture_preserves_return_code_and_bounded_stdout_but_not_stderr() -> None:
    result = _run(
        "import sys; sys.stdout.buffer.write(b'meta'); "
        "sys.stderr.buffer.write(b'credential=secret'); sys.exit(7)"
    )

    assert result.returncode == 7
    assert result.stdout == b"meta"
    assert result.stdout_bytes == 4
    assert result.stderr_bytes == len(b"credential=secret")
    assert not hasattr(result, "stderr")


def test_streaming_consumer_receives_stdout_without_buffering_it() -> None:
    consumed = bytearray()

    result = _run(
        "import sys; sys.stdout.buffer.write(b'a' * 131073)",
        stdout_limit=131073,
        consumer=consumed.extend,
    )

    assert consumed == b"a" * 131073
    assert result.stdout == b""
    assert result.stdout_bytes == 131073
    assert result.stderr_bytes == 0


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_exact_independent_pipe_limit_is_allowed(stream: str) -> None:
    target = "stdout" if stream == "stdout" else "stderr"
    result = _run(
        f"import sys; sys.{target}.buffer.write(b'x' * 4096)",
        stdout_limit=4096 if stream == "stdout" else 1,
        stderr_limit=4096 if stream == "stderr" else 1,
    )

    assert getattr(result, f"{stream}_bytes") == 4096


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_one_byte_over_independent_pipe_limit_kills_and_redacts(stream: str) -> None:
    secret = "do-not-leak-token"
    target = "stdout" if stream == "stdout" else "stderr"

    with pytest.raises(ProcessOutputLimitExceeded) as raised:
        _run(
            f"import sys, time; sys.{target}.buffer.write(b'x' * 4097); "
            f"sys.{target}.buffer.flush(); "
            f"sys.stderr.write('{secret}') if '{target}' == 'stderr' else None; "
            "time.sleep(30)",
            stdout_limit=4096 if stream == "stdout" else 64 * 1024,
            stderr_limit=4096 if stream == "stderr" else 64 * 1024,
        )

    assert str(raised.value) == "Subprocess output limit exceeded."
    assert secret not in str(raised.value)


def test_zero_limit_allows_empty_output_and_rejects_first_byte() -> None:
    result = _run("", stdout_limit=0, stderr_limit=0)
    assert result.stdout == b""

    with pytest.raises(ProcessOutputLimitExceeded):
        _run("print('x', end='')", stdout_limit=0)


def test_concurrent_readers_prevent_cross_pipe_deadlock() -> None:
    size = 1024 * 1024
    result = _run(
        "import sys, threading; "
        f"size={size}; "
        "a=threading.Thread(target=lambda: "
        "sys.stdout.buffer.write(b'o' * size)); "
        "b=threading.Thread(target=lambda: "
        "sys.stderr.buffer.write(b'e' * size)); "
        "a.start(); b.start(); a.join(); b.join()",
        stdout_limit=size,
        stderr_limit=size,
    )

    assert result.stdout == b"o" * size
    assert result.stdout_bytes == size
    assert result.stderr_bytes == size


def test_callback_failure_is_generic_and_stops_child() -> None:
    secret = "callback-secret"

    def fail(_chunk: bytes) -> None:
        raise RuntimeError(secret)

    started = time.monotonic()
    with pytest.raises(ProcessConsumerError) as raised:
        _run(
            "import sys, time; print('chunk', flush=True); time.sleep(30)",
            consumer=fail,
        )

    assert time.monotonic() - started < 3.0
    assert str(raised.value) == "Subprocess output consumer failed."
    assert secret not in str(raised.value)


def test_callback_base_exception_is_converted_to_generic_failure() -> None:
    def stop_thread(_chunk: bytes) -> None:
        raise KeyboardInterrupt("must-not-escape-worker")

    with pytest.raises(ProcessConsumerError) as raised:
        _run(
            "import sys, time; print('chunk', flush=True); time.sleep(30)",
            consumer=stop_thread,
        )

    assert str(raised.value) == "Subprocess output consumer failed."


def test_spawn_failure_redacts_command_and_os_detail() -> None:
    secret = "/missing/private-token-command"

    with pytest.raises(ProcessExecutionError) as raised:
        BoundedSubprocessExecutor().run(
            (secret,),
            deadline=_deadline(),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )

    assert str(raised.value) == "Subprocess execution failed."
    assert secret not in str(raised.value)


@pytest.mark.parametrize(
    ("failure_type", "expected_type", "expected_detail"),
    [
        (RuntimeError, ProcessExecutionError, "Subprocess execution failed."),
        (SystemExit, ProcessExecutionError, "Subprocess execution failed."),
        (KeyboardInterrupt, KeyboardInterrupt, ""),
    ],
    ids=["ordinary-exception", "control-flow-exception", "keyboard-interrupt"],
)
def test_reader_start_failure_cleans_child_and_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[BaseException],
    expected_type: type[BaseException],
    expected_detail: str,
) -> None:
    secret = "thread-resource-secret"
    spawned: dict[str, subprocess.Popen[bytes]] = {}
    real_popen = subprocess.Popen

    def recording_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        process = real_popen(*args, **kwargs)  # type: ignore[arg-type]
        spawned["process"] = process
        return process

    def fail_start(_thread: threading.Thread) -> None:
        raise failure_type(secret)

    monkeypatch.setattr(bounded_subprocess.subprocess, "Popen", recording_popen)
    monkeypatch.setattr(threading.Thread, "start", fail_start)

    with pytest.raises(expected_type) as raised:
        _run("import time; time.sleep(60)")

    assert str(raised.value) == expected_detail
    assert secret not in str(raised.value)
    assert spawned["process"].poll() is not None


def test_expired_deadline_does_not_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    deadline = ProcessDeadline.after(1.0, clock=clock)
    clock.value += 2.0

    def unexpected_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("spawn must not be called")

    monkeypatch.setattr(bounded_subprocess.subprocess, "Popen", unexpected_spawn)
    with pytest.raises(ProcessDeadlineExceeded):
        BoundedSubprocessExecutor().run(
            ("redacted",),
            deadline=deadline,
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )


def test_popen_uses_noninteractive_closed_descriptor_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_popen = subprocess.Popen
    observed: dict[str, object] = {}

    def recording_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        observed.update(kwargs)
        return real_popen(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bounded_subprocess.subprocess, "Popen", recording_popen)
    result = _run("print('ok', end='')")

    assert result.stdout == b"ok"
    assert observed["shell"] is False
    assert observed["stdin"] is subprocess.DEVNULL
    assert observed["stdout"] is subprocess.PIPE
    assert observed["stderr"] is subprocess.PIPE
    assert observed["close_fds"] is True
    if os.name == "posix":
        assert observed["start_new_session"] is True


def test_cwd_and_explicit_environment_are_forwarded(tmp_path: Path) -> None:
    result = BoundedSubprocessExecutor().run(
        _python(
            "import os, pathlib; "
            "print(pathlib.Path.cwd().name + ':' + os.environ['BOUND_VALUE'], end='')"
        ),
        deadline=_deadline(),
        stdout_limit_bytes=100,
        stderr_limit_bytes=100,
        cwd=tmp_path,
        env={"BOUND_VALUE": "present"},
    )

    assert result.stdout == f"{tmp_path.name}:present".encode()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize(
    ("outcomes", "expected_signals"),
    [
        (
            [
                ProcessLookupError(errno.ESRCH, "missing before TERM"),
            ],
            [signal.SIGTERM],
        ),
        (
            [
                None,
                ProcessLookupError(errno.ESRCH, "missing after TERM"),
            ],
            [signal.SIGTERM, 0],
        ),
        (
            [
                PermissionError(errno.EPERM, "Darwin zombie group"),
                PermissionError(errno.EPERM, "zombie before leader reap"),
                ProcessLookupError(errno.ESRCH, "missing after zombie reap"),
            ],
            [signal.SIGTERM, 0, 0],
        ),
        (
            [
                None,
                None,
                ProcessLookupError(errno.ESRCH, "missing before reap"),
            ],
            [signal.SIGTERM, 0, bounded_subprocess._POSIX_SIGKILL],
        ),
        (
            [
                OSError(errno.EIO, "transient signal error"),
                ProcessLookupError(errno.ESRCH, "missing during verification"),
            ],
            [signal.SIGTERM, 0],
        ),
    ],
    ids=[
        "missing-before-term",
        "missing-between-term-and-probe",
        "darwin-singleton-zombie",
        "missing-before-leader-reap",
        "transient-error-then-missing",
    ],
)
def test_posix_cleanup_reaps_leader_across_group_disappearance_races(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[BaseException | None],
    expected_signals: list[int],
) -> None:
    process = FakePosixProcess(poll_results=[0, 0])
    calls = _install_process_group_outcomes(monkeypatch, outcomes)
    lifecycle = _posix_lifecycle(process)

    lifecycle.stop(cleanup_expires_at=time.monotonic())
    lifecycle.stop(cleanup_expires_at=time.monotonic())

    assert calls == expected_signals
    assert len(process.wait_timeouts) == 1
    assert process.returncode == 0


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize(
    ("scenario", "wait_error"),
    [
        ("persistent-denial", None),
        ("surviving-descendants", None),
        (
            "wait-timeout",
            subprocess.TimeoutExpired(("redacted",), timeout=0),
        ),
        ("wait-os-error", OSError(errno.ECHILD, "private wait detail")),
    ],
)
def test_posix_cleanup_failures_are_terminal_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    wait_error: BaseException | None,
) -> None:
    def missing(detail: str) -> ProcessLookupError:
        return ProcessLookupError(errno.ESRCH, detail)

    if scenario == "persistent-denial":
        outcomes: list[BaseException | None] = [
            PermissionError(errno.EPERM, "denied TERM"),
            PermissionError(errno.EPERM, "denied probe"),
            PermissionError(errno.EPERM, "denied KILL"),
            PermissionError(errno.EPERM, "denied final probe"),
        ]
        poll_results = [0, 0]
    elif scenario == "surviving-descendants":
        outcomes = [None, None, None, None]
        poll_results = [0, 0]
    elif scenario == "wait-timeout":
        outcomes = [missing("gone before TERM")]
        poll_results = [None, None, None, None]
    else:
        outcomes = [missing("gone before TERM")]
        poll_results = [0, 0, 0]

    process = FakePosixProcess(
        poll_results=poll_results,
        wait_error=wait_error,
    )
    calls = _install_process_group_outcomes(monkeypatch, outcomes)
    lifecycle = _posix_lifecycle(process)

    with pytest.raises(ProcessCleanupError) as first:
        lifecycle.stop(cleanup_expires_at=time.monotonic())
    calls_after_failure = list(calls)
    waits_after_failure = list(process.wait_timeouts)
    polls_after_failure = process.poll_calls
    with pytest.raises(ProcessCleanupError) as second:
        lifecycle.stop(cleanup_expires_at=time.monotonic() + 60)

    assert str(first.value) == "Subprocess cleanup failed."
    assert str(second.value) == "Subprocess cleanup failed."
    assert calls == calls_after_failure
    assert process.wait_timeouts == waits_after_failure
    assert process.poll_calls == polls_after_failure + 1
    assert "private" not in str(first.value)


def test_process_group_signal_retries_eintr_only_within_cleanup_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _install_process_group_outcomes(
        monkeypatch,
        [InterruptedError(errno.EINTR, "interrupted"), None],
    )

    result = bounded_subprocess._signal_process_group(
        FakePosixProcess.pid,
        signal.SIGTERM,
        expires_at=time.monotonic() + 1,
    )

    assert result is bounded_subprocess._ProcessGroupResult.OK
    assert calls == [signal.SIGTERM, signal.SIGTERM]


def test_process_group_signal_stops_eintr_retries_at_cleanup_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _install_process_group_outcomes(
        monkeypatch,
        [
            InterruptedError(errno.EINTR, "first interruption"),
            InterruptedError(errno.EINTR, "second interruption"),
        ],
    )
    clock_values = iter([100.0, 101.0])
    monkeypatch.setattr(
        bounded_subprocess.time,
        "monotonic",
        lambda: next(clock_values),
    )

    result = bounded_subprocess._signal_process_group(
        FakePosixProcess.pid,
        signal.SIGTERM,
        expires_at=100.5,
    )

    assert result is bounded_subprocess._ProcessGroupResult.FAILED
    assert calls == [signal.SIGTERM, signal.SIGTERM]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize(
    "failure_type",
    [
        ProcessOutputLimitExceeded,
        ProcessDeadlineExceeded,
        ProcessConsumerError,
    ],
)
def test_darwin_zombie_cleanup_preserves_primary_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[ProcessExecutionError],
) -> None:
    process = FakePosixProcess(poll_results=[0, 0])
    calls = _install_process_group_outcomes(
        monkeypatch,
        [
            PermissionError(errno.EPERM, "Darwin zombie group"),
            PermissionError(errno.EPERM, "zombie before leader reap"),
            ProcessLookupError(errno.ESRCH, "missing after zombie reap"),
        ],
    )
    lifecycle = _posix_lifecycle(process)
    executor = BoundedSubprocessExecutor()
    primary = failure_type("primary failure")

    with pytest.raises(failure_type) as raised:
        try:
            raise primary
        except ProcessExecutionError as caught:
            executor._cleanup_failure(lifecycle, threads=(), primary=caught)
            raise

    assert raised.value is primary
    assert calls == [signal.SIGTERM, 0, 0]
    assert len(process.wait_timeouts) == 1


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_posix_cleanup_control_flow_failure_is_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = FakePosixProcess(poll_results=[0])
    lifecycle = _posix_lifecycle(process)

    def interrupt_cleanup(*, cleanup_expires_at: float) -> None:
        assert cleanup_expires_at > 0
        raise KeyboardInterrupt

    monkeypatch.setattr(lifecycle, "_stop_once", interrupt_cleanup)

    with pytest.raises(KeyboardInterrupt):
        lifecycle.stop(cleanup_expires_at=time.monotonic() + 1)
    with pytest.raises(ProcessCleanupError) as raised:
        lifecycle.stop(cleanup_expires_at=time.monotonic() + 60)

    assert str(raised.value) == "Subprocess cleanup failed."
    assert process.poll_calls == 1


def test_deadline_kills_and_reaps_contained_descendants() -> None:
    descendant_pid = bytearray()
    source = """
import signal
import subprocess
import sys
import time

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

def stop(_signum, _frame):
    child.wait(timeout=5)
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
print(child.pid, flush=True)
time.sleep(60)
"""

    with pytest.raises(ProcessDeadlineExceeded):
        _run(
            source,
            consumer=descendant_pid.extend,
            deadline=ProcessDeadline.after(1.0 if os.name == "nt" else 0.25),
        )

    pid = int(descendant_pid.strip())
    _assert_pid_terminated(pid)


def test_leader_exit_with_inherited_pipe_is_still_bounded_by_deadline() -> None:
    descendant_pid = bytearray()
    source = """
import subprocess
import sys

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
"""

    with pytest.raises(ProcessDeadlineExceeded):
        _run(
            source,
            consumer=descendant_pid.extend,
            deadline=ProcessDeadline.after(1.0 if os.name == "nt" else 0.25),
        )

    pid = int(descendant_pid.strip())
    _assert_pid_terminated(pid)


def test_successful_leader_exit_still_cleans_descendant_with_closed_pipes() -> None:
    source = """
import subprocess
import sys

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
"""

    result = _run(source)

    assert result.returncode == 0
    pid = int(result.stdout.strip())
    _assert_pid_terminated(pid)


_NEVER_REAPING_INIT_HARNESS = r"""
import ctypes
import json
import sys
import time

from lab_tracker.bounded_subprocess import (
    BoundedSubprocessExecutor,
    ProcessDeadline,
    ProcessExecutionError,
)

PR_SET_CHILD_SUBREAPER = 36
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), "prctl(PR_SET_CHILD_SUBREAPER) failed")
# From here on this process adopts every orphaned descendant and, like a
# server running as PID 1 without an init, never waits for them.

INHERITED_PIPE = '''
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
'''
CLOSED_PIPES = '''
import subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
'''


def state_of(pid):
    with open(f"/proc/{pid}/stat", "rb") as stat_file:
        raw = stat_file.read()
    fields = raw[raw.rfind(b")") + 2 :].split()
    return {"state": fields[0].decode(), "ppid": int(fields[1])}


executor = BoundedSubprocessExecutor()
report = {"maximum_cleanup_seconds": executor.maximum_cleanup_seconds}
for name, source, deadline_seconds in (
    ("inherited_pipe", INHERITED_PIPE, 0.25),
    ("closed_pipes", CLOSED_PIPES, 5.0),
):
    pid_bytes = bytearray()
    started = time.monotonic()
    outcome = "returned"
    returncode = None
    try:
        returncode = executor.run(
            (sys.executable, "-c", source),
            deadline=ProcessDeadline.after(deadline_seconds),
            stdout_limit_bytes=1024,
            stderr_limit_bytes=1024,
            stdout_consumer=pid_bytes.extend,
        ).returncode
    except ProcessExecutionError as error:
        outcome = type(error).__name__
    elapsed = time.monotonic() - started
    descendant = int(pid_bytes.strip())
    report[name] = {
        "outcome": outcome,
        "returncode": returncode,
        "elapsed": elapsed,
        "deadline_seconds": deadline_seconds,
        "descendant": state_of(descendant),
    }
report["harness_pid"] = __import__("os").getpid()
print(json.dumps(report), flush=True)
"""


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="requires Linux child subreapers and /proc",
)
def test_zombie_only_group_is_terminated_under_never_reaping_init() -> None:
    completed = subprocess.run(  # noqa: S603 - fixed Python test harness
        _python(_NEVER_REAPING_INIT_HARNESS),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    report = json.loads(completed.stdout)
    maximum_cleanup = report["maximum_cleanup_seconds"]

    inherited = report["inherited_pipe"]
    assert inherited["outcome"] == "ProcessDeadlineExceeded"
    closed = report["closed_pipes"]
    assert closed["outcome"] == "returned"
    assert closed["returncode"] == 0
    for scenario in (inherited, closed):
        # The killed descendant was adopted by the harness and is still an
        # unreaped zombie: cleanup succeeded without any init reaping it.
        assert scenario["descendant"] == {
            "state": "Z",
            "ppid": report["harness_pid"],
        }
    assert inherited["elapsed"] < (
        inherited["deadline_seconds"] + maximum_cleanup + 0.75
    )
    assert closed["elapsed"] < maximum_cleanup + 2.0


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_live_group_member_that_survives_kill_still_fails_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_killpg = os.killpg
    signals: list[int] = []

    def killpg_that_cannot_kill(process_group_id: int, signum: int) -> None:
        signals.append(signum)
        if signum == bounded_subprocess._POSIX_SIGKILL:
            # Report delivery without killing, as for a member that survives.
            real_killpg(process_group_id, 0)
            return
        real_killpg(process_group_id, signum)

    monkeypatch.setattr(
        bounded_subprocess,
        "_kill_process_group",
        killpg_that_cannot_kill,
    )
    # SIG_IGN survives exec, so the descendant ignores SIGTERM from birth.
    source = """
import signal
import subprocess
import sys

signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
"""
    executor = BoundedSubprocessExecutor(
        terminate_grace_seconds=0.05,
        kill_grace_seconds=0.20,
    )
    descendant_pid = bytearray()
    started = time.monotonic()
    try:
        with pytest.raises(ProcessCleanupError) as raised:
            executor.run(
                _python(source),
                deadline=_deadline(),
                stdout_limit_bytes=1024,
                stderr_limit_bytes=1024,
                stdout_consumer=descendant_pid.extend,
            )
        elapsed = time.monotonic() - started
        pid = int(descendant_pid.strip())
        assert _pid_is_running(pid)
    finally:
        if descendant_pid.strip():
            with suppress(ProcessLookupError):
                os.kill(int(descendant_pid.strip()), bounded_subprocess._POSIX_SIGKILL)

    assert str(raised.value) == "Subprocess cleanup failed."
    assert bounded_subprocess._POSIX_SIGKILL in signals
    assert elapsed < executor.maximum_cleanup_seconds + 2.0
    _assert_pid_terminated(pid)


def _write_proc_stat(
    root: Path,
    pid: int,
    *,
    state: str,
    process_group_id: int,
    threads: int = 1,
    comm: str = "python3",
) -> None:
    fields = [
        state,
        "1",
        str(process_group_id),
        str(process_group_id),
        "0",
        "-1",
        "4194304",
        *(["0"] * 8),
        "20",
        "0",
        str(threads),
        "0",
        "12345",
    ]
    process_dir = root / str(pid)
    process_dir.mkdir()
    (process_dir / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")


@pytest.fixture
def fake_proc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    if os.name != "posix":
        pytest.skip("requires POSIX symlinks")
    root = tmp_path / "proc"
    root.mkdir()
    (root / "self").symlink_to(str(os.getpid()))
    (root / "meminfo").write_text("MemTotal: 1 kB\n")
    monkeypatch.setattr(bounded_subprocess, "_PROC_ROOT", str(root))
    monkeypatch.setattr(sys, "platform", "linux")
    return root


def test_zombie_scan_accepts_group_whose_members_are_all_zombies(
    fake_proc: Path,
) -> None:
    _write_proc_stat(fake_proc, 500, state="Z", process_group_id=500)
    _write_proc_stat(
        fake_proc,
        501,
        state="X",
        process_group_id=500,
        comm="evil) R 1 500 (name",
    )
    _write_proc_stat(fake_proc, 502, state="S", process_group_id=777)

    assert bounded_subprocess._process_group_has_only_zombies(500) is True


@pytest.mark.parametrize(
    "member",
    [
        {"state": "S"},
        {"state": "R"},
        {"state": "D"},
        {"state": "T"},
        # Linux shows a process whose main thread exited as Z while other
        # threads still run; only a single-thread zombie is really dead.
        {"state": "Z", "threads": 2},
    ],
    ids=["sleeping", "running", "uninterruptible", "stopped", "zombie-leader-thread"],
)
def test_zombie_scan_rejects_group_with_live_member(
    fake_proc: Path,
    member: dict[str, object],
) -> None:
    _write_proc_stat(fake_proc, 500, state="Z", process_group_id=500)
    _write_proc_stat(
        fake_proc,
        503,
        state=str(member["state"]),
        process_group_id=500,
        threads=int(str(member.get("threads", 1))),
    )

    assert bounded_subprocess._process_group_has_only_zombies(500) is False


def test_zombie_scan_is_inconclusive_without_group_members(fake_proc: Path) -> None:
    _write_proc_stat(fake_proc, 502, state="Z", process_group_id=777)

    assert bounded_subprocess._process_group_has_only_zombies(500) is False


@pytest.mark.parametrize(
    "corruption",
    ["unparseable-stat", "foreign-pid-namespace", "unreadable-stat", "no-proc"],
)
def test_zombie_scan_fails_closed_when_proc_is_not_authoritative(
    fake_proc: Path,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    _write_proc_stat(fake_proc, 500, state="Z", process_group_id=500)
    if corruption == "unparseable-stat":
        bad = fake_proc / "504"
        bad.mkdir()
        (bad / "stat").write_text("504 (truncated")
    elif corruption == "foreign-pid-namespace":
        (fake_proc / "self").unlink()
        (fake_proc / "self").symlink_to("1")
    elif corruption == "unreadable-stat":
        (fake_proc / "505").mkdir()
        (fake_proc / "505" / "stat").mkdir()
    else:
        monkeypatch.setattr(
            bounded_subprocess,
            "_PROC_ROOT",
            str(fake_proc / "missing"),
        )

    assert bounded_subprocess._process_group_has_only_zombies(500) is False


def test_zombie_scan_is_linux_only(
    fake_proc: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_proc_stat(fake_proc, 500, state="Z", process_group_id=500)
    monkeypatch.setattr(sys, "platform", "darwin")

    assert bounded_subprocess._process_group_has_only_zombies(500) is False


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize(
    ("kill_outcome", "expected_signals", "zombie_scans", "succeeds"),
    [
        (None, [signal.SIGTERM, 0, "KILL", 0], 1, True),
        (
            PermissionError(errno.EPERM, "denied KILL"),
            [signal.SIGTERM, 0, "KILL", 0],
            0,
            False,
        ),
    ],
    ids=["after-delivered-kill", "never-without-delivered-kill"],
)
def test_zombie_only_group_is_accepted_only_after_delivered_kill(
    monkeypatch: pytest.MonkeyPatch,
    kill_outcome: BaseException | None,
    expected_signals: list[int | str],
    zombie_scans: int,
    succeeds: bool,
) -> None:
    process = FakePosixProcess()
    calls = _install_process_group_outcomes(
        monkeypatch,
        [None, None, kill_outcome, None],
    )
    scanned_after: list[list[int]] = []

    def fake_zombie_scan(process_group_id: int) -> bool:
        assert process_group_id == FakePosixProcess.pid
        scanned_after.append(list(calls))
        return True

    monkeypatch.setattr(
        bounded_subprocess,
        "_process_group_has_only_zombies",
        fake_zombie_scan,
    )
    lifecycle = _posix_lifecycle(process)

    if succeeds:
        lifecycle.stop(cleanup_expires_at=time.monotonic())
        lifecycle.stop(cleanup_expires_at=time.monotonic())
    else:
        with pytest.raises(ProcessCleanupError):
            lifecycle.stop(cleanup_expires_at=time.monotonic())

    sigkill = bounded_subprocess._POSIX_SIGKILL
    assert calls == [sigkill if s == "KILL" else s for s in expected_signals]
    assert len(scanned_after) == zombie_scans
    for observed in scanned_after:
        assert sigkill in observed
    assert process.returncode == 0


def test_cleanup_uses_one_advertised_absolute_bound() -> None:
    executor = BoundedSubprocessExecutor(
        terminate_grace_seconds=0.05,
        kill_grace_seconds=0.10,
    )
    execution_seconds = 1.0 if os.name == "nt" else 0.10
    started = time.monotonic()

    with pytest.raises(ProcessDeadlineExceeded):
        executor.run(
            _python(
                "import signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)"
            ),
            deadline=ProcessDeadline.after(execution_seconds),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )

    elapsed = time.monotonic() - started
    # Process startup and scheduler jitter get a small allowance; cleanup does
    # not receive a fresh full timeout at each phase.
    assert elapsed < execution_seconds + executor.maximum_cleanup_seconds + 0.50


def test_successful_containment_cleanup_is_outside_execution_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    deadline = ProcessDeadline.after(1.0, clock=clock)
    process = subprocess.Popen(  # noqa: S603 - fixed Python test command
        _python("print('ok', end='')"),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
    )

    class AdvancingCleanupLifecycle:
        def __init__(self) -> None:
            self.process = process

        def finish(self, *, cleanup_expires_at: float) -> None:
            assert cleanup_expires_at > time.monotonic()
            clock.value = deadline.expires_at + 10.0

        def stop(self, *, cleanup_expires_at: float) -> None:
            assert cleanup_expires_at > time.monotonic()
            if process.poll() is None:
                process.kill()
            process.wait()

        def close_pipes(self) -> None:
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()

        def close_containment(self) -> None:
            pass

    executor = BoundedSubprocessExecutor()
    lifecycle = AdvancingCleanupLifecycle()
    monkeypatch.setattr(
        executor,
        "_spawn_lifecycle",
        lambda *_args, **_kwargs: lifecycle,
    )

    result = executor.run(
        ("ignored",),
        deadline=deadline,
        stdout_limit_bytes=10,
        stderr_limit_bytes=10,
    )

    assert result.returncode == 0
    assert result.stdout == b"ok"
    assert deadline.remaining() == 0.0


def test_unknown_platform_fails_closed_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_spawn(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("spawn must not be called")

    monkeypatch.setattr(bounded_subprocess.subprocess, "Popen", unexpected_spawn)
    with pytest.raises(ProcessUnsupportedPlatformError) as raised:
        BoundedSubprocessExecutor(_platform_name="unsupported").run(
            ("redacted",),
            deadline=_deadline(),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )
    assert str(raised.value) == "Subprocess execution is unavailable on this platform."


def test_invalid_commands_limits_and_cleanup_configuration_fail_before_spawn() -> None:
    with pytest.raises(ValueError, match="non-empty executable"):
        BoundedSubprocessExecutor().run(
            (),
            deadline=_deadline(),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )
    with pytest.raises(ValueError, match="non-empty executable"):
        BoundedSubprocessExecutor().run(
            "not-an-argv",  # type: ignore[arg-type]
            deadline=_deadline(),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )
    with pytest.raises(ValueError, match="NUL-free"):
        BoundedSubprocessExecutor().run(
            ("unused", "bad\x00argument"),
            deadline=_deadline(),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )
    with pytest.raises(ValueError, match="non-negative"):
        BoundedSubprocessExecutor().run(
            ("unused",),
            deadline=_deadline(),
            stdout_limit_bytes=-1,
            stderr_limit_bytes=1,
        )
    with pytest.raises(ValueError, match="positive integer"):
        BoundedSubprocessExecutor(chunk_size=0)
    with pytest.raises(ValueError, match="between 0 and 5"):
        BoundedSubprocessExecutor(terminate_grace_seconds=float("inf"))


def test_reader_threads_are_named_and_joined() -> None:
    before = {thread.ident for thread in threading.enumerate()}
    _run("print('ok')")
    leaked = [
        thread
        for thread in threading.enumerate()
        if thread.ident not in before and thread.name.startswith("lab-tracker-process-")
    ]
    assert leaked == []


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX sessions")
def test_readers_stranded_by_an_escaped_descendant_do_not_block_shutdown(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "escaped.pid"
    source = f"""
import subprocess
import sys

escaped = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    start_new_session=True,
)
open({str(pid_file)!r}, "w").write(str(escaped.pid))
"""
    before = {thread.ident for thread in threading.enumerate()}
    executor = BoundedSubprocessExecutor(
        terminate_grace_seconds=0.1,
        kill_grace_seconds=0.1,
    )
    started = time.monotonic()
    try:
        with pytest.raises((ProcessCleanupError, ProcessDeadlineExceeded)):
            executor.run(
                _python(source),
                deadline=_deadline(1.0),
                stdout_limit_bytes=1024,
                stderr_limit_bytes=1024,
            )
        assert time.monotonic() - started < 1.0 + executor.maximum_cleanup_seconds + 1.0
        stranded = [
            thread
            for thread in threading.enumerate()
            if thread.ident not in before
            and thread.name.startswith("lab-tracker-process-")
            and thread.is_alive()
        ]
        # Linux can leave readers blocked on inherited pipes, while macOS can
        # unblock them when cleanup closes our descriptors. Any stranded reader
        # must not keep the interpreter alive, and neither case may report success.
        assert all(thread.daemon for thread in stranded)
    finally:
        with suppress(FileNotFoundError, ValueError, ProcessLookupError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires real Windows Job Objects")
def test_windows_failure_before_assignment_never_executes_child(
    tmp_path: Path,
) -> None:
    from lab_tracker._windows_job import (
        CtypesWindowsJobApi,
        WindowsJobOperationError,
    )

    marker = tmp_path / "must-not-run"

    class RejectBeforeAssignment:
        def __init__(self) -> None:
            self._delegate = CtypesWindowsJobApi()

        def create_kill_on_close_job(self) -> int:
            return self._delegate.create_kill_on_close_job()

        def open_process_for_assignment(self, _pid: int) -> int:
            raise WindowsJobOperationError(
                "private assignment failure must be redacted"
            )

        def close_handle(self, handle: int) -> None:
            self._delegate.close_handle(handle)

    with pytest.raises(ProcessExecutionError) as raised:
        BoundedSubprocessExecutor(
            _windows_api=RejectBeforeAssignment(),  # type: ignore[arg-type]
        ).run(
            _python(
                "from pathlib import Path; "
                f"Path({str(marker)!r}).write_text('executed')"
            ),
            deadline=_deadline(),
            stdout_limit_bytes=1,
            stderr_limit_bytes=1,
        )

    assert str(raised.value) == "Subprocess execution failed."
    assert "private assignment failure" not in str(raised.value)
    assert not marker.exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires real Windows handles")
def test_windows_executor_does_not_leak_process_job_or_pipe_handles() -> None:
    before = _windows_handle_count()
    source = """
import subprocess
import sys

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
"""

    for _ in range(6):
        result = _run(source)
        _assert_pid_terminated(int(result.stdout.strip()))
    gc.collect()

    assert _windows_handle_count() <= before + 2


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires real Windows Job Objects")
@pytest.mark.parametrize(
    ("failure_mode", "expected_error"),
    [
        ("stdout", ProcessOutputLimitExceeded),
        ("stderr", ProcessOutputLimitExceeded),
        ("consumer", ProcessConsumerError),
    ],
)
def test_windows_failure_kills_descendant_tree(
    tmp_path: Path,
    failure_mode: str,
    expected_error: type[ProcessExecutionError],
) -> None:
    child_pid_path = tmp_path / f"{failure_mode}-child-pid"
    source = f"""
import pathlib
import subprocess
import sys
import time

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid))
if {failure_mode!r} == "stdout":
    sys.stdout.buffer.write(b"x" * 4097)
    sys.stdout.buffer.flush()
elif {failure_mode!r} == "stderr":
    sys.stderr.buffer.write(b"x" * 4097)
    sys.stderr.buffer.flush()
else:
    print("consumer-trigger", flush=True)
time.sleep(60)
"""

    def fail_consumer(_chunk: bytes) -> None:
        raise RuntimeError("consumer-private-detail")

    with pytest.raises(expected_error):
        _run(
            source,
            stdout_limit=4096,
            stderr_limit=4096,
            consumer=fail_consumer if failure_mode == "consumer" else None,
        )

    child_pid = int(child_pid_path.read_text())
    _assert_pid_terminated(child_pid)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires real Windows Job Objects")
def test_windows_job_close_is_tree_wide_backstop_when_terminate_fails() -> None:
    from lab_tracker._windows_job import (
        CtypesWindowsJobApi,
        WindowsJobCleanupError,
    )

    descendant_pid = bytearray()

    class FailExplicitTermination:
        def __init__(self) -> None:
            self._delegate = CtypesWindowsJobApi()

        def __getattr__(self, name: str) -> object:
            return getattr(self._delegate, name)

        def terminate_job(self, _job_handle: int) -> None:
            raise WindowsJobCleanupError(
                "private termination failure must be redacted"
            )

    def capture_then_fail(chunk: bytes) -> None:
        descendant_pid.extend(chunk)
        raise RuntimeError("consumer-private-detail")

    source = """
import subprocess
import sys
import time

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
time.sleep(60)
"""
    with pytest.raises(ProcessCleanupError) as raised:
        BoundedSubprocessExecutor(
            _windows_api=FailExplicitTermination(),  # type: ignore[arg-type]
        ).run(
            _python(source),
            deadline=_deadline(),
            stdout_limit_bytes=100,
            stderr_limit_bytes=100,
            stdout_consumer=capture_then_fail,
        )

    assert str(raised.value) == "Subprocess cleanup failed."
    assert "private termination failure" not in str(raised.value)
    _assert_pid_terminated(int(descendant_pid.strip()))


def _assert_pid_terminated(pid: int) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _pid_is_running(pid):
            return
        time.sleep(0.01)
    pytest.fail(f"child process {pid} was not terminated")


def _pid_is_running(pid: int) -> bool:
    if os.name == "nt":
        return _windows_pid_is_running(pid)
    if sys.platform.startswith("linux"):
        # A killed descendant is re-parented to init; it is terminated once it
        # is a zombie, whether or not init ever reaps it.
        try:
            with open(f"/proc/{pid}/stat", "rb") as stat_file:
                raw = stat_file.read()
        except (FileNotFoundError, ProcessLookupError):
            return False
        return raw[raw.rfind(b")") + 2 :].split()[0] not in {b"Z", b"X"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _windows_pid_is_running(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [
        ctypes.c_uint32,
        ctypes.c_int32,
        ctypes.c_uint32,
    ]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int32
    process_handle = kernel32.OpenProcess(0x00100000, 0, pid)
    if not process_handle:
        return False
    try:
        return kernel32.WaitForSingleObject(process_handle, 0) == 0x00000102
    finally:
        kernel32.CloseHandle(process_handle)


def _windows_handle_count() -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetProcessHandleCount.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    kernel32.GetProcessHandleCount.restype = ctypes.c_int32
    count = ctypes.c_uint32()
    assert kernel32.GetProcessHandleCount(
        kernel32.GetCurrentProcess(),
        ctypes.byref(count),
    )
    return int(count.value)
