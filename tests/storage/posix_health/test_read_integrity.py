from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import read_environment, run_raw_helper

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


def _file_metadata(**changes: int) -> SimpleNamespace:
    values = {
        "st_mode": stat.S_IFREG | stat.S_IRUSR,
        "st_dev": 1,
        "st_ino": 2,
        "st_size": 3,
        "st_mtime_ns": 4,
        "st_ctime_ns": 5,
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_misleading_stable_zero_size_emits_one_proof_byte_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "fstat", lambda _fd: _file_metadata(st_size=0))
    monkeypatch.setattr(helper.os, "read", lambda _fd, _count: b"x")
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    with pytest.raises(helper._Failed):
        helper._stream_stable_regular_file(10, 1)

    assert output == [b"x"]


def test_short_read_fails_after_only_the_observed_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "fstat", lambda _fd: _file_metadata())
    monkeypatch.setattr(helper.os, "read", lambda _fd, _count: b"a")
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    with pytest.raises(helper._Failed):
        helper._stream_stable_regular_file(10, 3)

    assert output == []


@pytest.mark.parametrize(
    "changed",
    (
        {"st_mode": stat.S_IFDIR | stat.S_IRUSR},
        {"st_dev": 9},
        {"st_ino": 9},
        {"st_size": 2},
        {"st_mtime_ns": 9},
        {"st_ctime_ns": 9},
    ),
)
def test_same_handle_metadata_drift_fails_after_eof_proof(
    monkeypatch: pytest.MonkeyPatch,
    changed: dict[str, int],
) -> None:
    metadata = iter((_file_metadata(), _file_metadata(**changed)))
    reads = iter((b"abc", b""))
    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "fstat", lambda _fd: next(metadata))
    monkeypatch.setattr(helper.os, "read", lambda _fd, _count: next(reads))
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    with pytest.raises(helper._Failed):
        helper._stream_stable_regular_file(10, 3)

    assert output == [b"abc"]


def test_growth_proof_byte_is_the_only_read_beyond_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = iter((b"abc", b"x"))
    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "fstat", lambda _fd: _file_metadata())
    monkeypatch.setattr(helper.os, "read", lambda _fd, count: next(reads)[:count])
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    with pytest.raises(helper._Failed):
        helper._stream_stable_regular_file(10, 3)

    assert b"".join(output) == b"abcx"


def test_oversize_preflight_performs_no_read_or_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(helper.os, "fstat", lambda _fd: _file_metadata(st_size=4))

    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("oversize input reached bytes")

    monkeypatch.setattr(helper.os, "read", fail)
    monkeypatch.setattr(helper, "_write_stdout", fail)

    with pytest.raises(helper._Failed):
        helper._stream_stable_regular_file(10, 3)


def test_read_base_exception_closes_every_retained_descriptor_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    close_calls: list[int] = []

    def interrupt_after_ownership(
        _selected: helper._SelectedPath,
        owned: list[int],
    ) -> object:
        owned.extend((30, 31))
        raise KeyboardInterrupt("private read diagnostic")

    monkeypatch.setattr(helper, "_regular_file_open_flags", lambda: 1)
    monkeypatch.setattr(helper, "_open_selected_scope", interrupt_after_ownership)
    monkeypatch.setattr(helper.os, "close", close_calls.append)

    with pytest.raises(helper._Failed):
        helper._read_selected_file(
            helper._SelectedPath(
                root="/grant",
                root_components=("grant",),
                candidate_components=("artifact.bin",),
            ),
            1,
        )

    assert close_calls == [31, 30]


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux procfs")
def test_native_procfs_misleading_size_cannot_verify_a_prefix() -> None:
    candidate = Path("/proc/self/cmdline")

    completed = run_raw_helper(
        read_environment(str(candidate), "/proc", 64),
    )

    assert completed.returncode == helper.FAILED_EXIT
    assert len(completed.stdout) == 1
    assert completed.stderr == b""
