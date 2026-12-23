from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import enumeration_environment, environment

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


def test_injected_base_exception_closes_every_owned_descriptor_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = iter((10, 11))
    close_calls: list[int] = []
    access_calls = 0

    monkeypatch.setattr(
        helper.os,
        "open",
        lambda *_args, **_kwargs: next(opened),
    )
    monkeypatch.setattr(
        helper.os,
        "stat",
        lambda *_args, **_kwargs: SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_dev=1,
            st_ino=2,
        ),
    )
    monkeypatch.setattr(
        helper.os,
        "fstat",
        lambda _fd: SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_dev=1,
            st_ino=2,
        ),
    )

    def interrupt_second_access(
        _path: str,
        _mode: int,
        **_kwargs: object,
    ) -> bool:
        nonlocal access_calls
        access_calls += 1
        if access_calls == 2:
            raise KeyboardInterrupt("private target diagnostic")
        return True

    monkeypatch.setattr(helper.os, "access", interrupt_second_access)
    monkeypatch.setattr(helper.os, "close", lambda fd: close_calls.append(fd))

    result = helper.main(
        ("helper",),
        environment("/grant/child", ["/grant"]),
    )

    assert result == helper.FAILED_EXIT
    assert close_calls == [11, 10]


def test_cleanup_failure_still_attempts_all_owned_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened = iter((20, 21))
    close_calls: list[int] = []

    monkeypatch.setattr(
        helper.os,
        "open",
        lambda *_args, **_kwargs: next(opened),
    )
    monkeypatch.setattr(
        helper.os,
        "stat",
        lambda *_args, **_kwargs: SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_dev=1,
            st_ino=2,
        ),
    )
    monkeypatch.setattr(
        helper.os,
        "fstat",
        lambda _fd: SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_dev=1,
            st_ino=2,
        ),
    )
    monkeypatch.setattr(helper.os, "access", lambda *_args, **_kwargs: True)

    def fail_first_close(fd: int) -> None:
        close_calls.append(fd)
        if fd == 21:
            raise OSError("private close diagnostic")

    monkeypatch.setattr(helper.os, "close", fail_first_close)

    result = helper.main(
        ("helper",),
        environment("/grant/child", ["/grant"]),
    )

    assert result == helper.FAILED_EXIT
    assert close_calls == [21, 20]


@pytest.mark.parametrize("failure_site", ("scandir", "stat", "open"))
def test_enumeration_ambiguous_failure_emits_no_partial_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_site: str,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    (root / "artifact.bin").write_bytes(b"artifact")
    output: list[bytes] = []
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    def interrupt(*_args: object, **_kwargs: object) -> object:
        raise KeyboardInterrupt("private enumeration diagnostic")

    if failure_site == "scandir":
        monkeypatch.setattr(helper.os, "scandir", interrupt)
    elif failure_site == "stat":
        real_stat = helper.os.stat

        def interrupt_leaf_stat(
            path: str,
            *,
            dir_fd: int | None = None,
            follow_symlinks: bool = True,
        ) -> os.stat_result:
            if os.fspath(path) == "artifact.bin" and dir_fd is not None:
                raise KeyboardInterrupt("private enumeration diagnostic")
            return real_stat(
                path,
                dir_fd=dir_fd,
                follow_symlinks=follow_symlinks,
            )

        monkeypatch.setattr(helper.os, "stat", interrupt_leaf_stat)
    else:
        real_open = helper.os.open

        def interrupt_relative_open(
            path: str,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if os.fspath(path) == "." and dir_fd is not None:
                raise KeyboardInterrupt("private enumeration diagnostic")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(helper.os, "open", interrupt_relative_open)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=10,
            max_directories=10,
        ),
    )

    assert result == helper.FAILED_EXIT
    assert output == []


def test_enumeration_scandir_close_failure_emits_no_output_and_closes_descriptors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    real_scandir = helper.os.scandir
    real_close = helper.os.close
    descriptor_closes: list[int] = []
    output: list[bytes] = []

    class FailingCloseIterator:
        def __init__(self, fd: int) -> None:
            self._iterator = real_scandir(fd)

        def __iter__(self) -> FailingCloseIterator:
            return self

        def __next__(self) -> os.DirEntry[str]:
            return next(self._iterator)

        def close(self) -> None:
            self._iterator.close()
            raise OSError("private scandir close diagnostic")

    def recording_close(fd: int) -> None:
        descriptor_closes.append(fd)
        real_close(fd)

    monkeypatch.setattr(helper.os, "scandir", FailingCloseIterator)
    monkeypatch.setattr(helper.os, "close", recording_close)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=1,
            max_directories=1,
        ),
    )

    assert result == helper.FAILED_EXIT
    assert output == []
    assert len(descriptor_closes) == len(set(descriptor_closes))


def test_enumeration_descriptor_cleanup_failure_emits_no_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    real_close = helper.os.close
    close_calls: list[int] = []
    output: list[bytes] = []
    failed = False

    def fail_one_close(fd: int) -> None:
        nonlocal failed
        close_calls.append(fd)
        real_close(fd)
        if not failed:
            failed = True
            raise OSError("private descriptor close diagnostic")

    monkeypatch.setattr(helper.os, "close", fail_one_close)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=1,
            max_directories=1,
        ),
    )

    assert result == helper.FAILED_EXIT
    assert output == []
    assert close_calls
