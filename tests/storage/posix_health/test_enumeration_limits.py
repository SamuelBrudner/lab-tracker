from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import completed_enumeration, enumeration_environment

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


def test_enumeration_zero_limits_have_exact_no_traversal_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a zero-limit enumeration reached the filesystem")

    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "open", fail)
    monkeypatch.setattr(helper.os, "scandir", fail)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    files_zero = helper.main(
        ("helper",),
        enumeration_environment(
            ["/grant"],
            target_name=None,
            max_files=0,
            max_directories=10,
        ),
    )
    assert files_zero == helper.COMPLETE_EXIT
    assert b"".join(output) == (
        b'{"candidates":[],"directories":0,"status":"complete","v":1}'
    )

    output.clear()
    directories_zero = helper.main(
        ("helper",),
        enumeration_environment(
            ["/grant"],
            target_name=None,
            max_files=1,
            max_directories=0,
        ),
    )
    assert directories_zero == helper.COMPLETE_EXIT
    assert b"".join(output) == (
        b'{"candidates":[],"directories":0,"status":"limit","v":1}'
    )


def test_enumeration_stdout_is_canonical_and_only_emitted_after_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "fallback.bin").write_bytes(b"fallback")
    (nested / "target.bin").write_bytes(b"target")
    owned_at_write: list[list[int]] = []
    real_close_all = helper._close_all
    close_snapshots: list[list[int]] = []
    output: list[bytes] = []

    def recording_close_all(owned: list[int]) -> bool:
        close_snapshots.append(list(owned))
        return real_close_all(owned)

    def record_output(data: bytes) -> None:
        owned_at_write.append(close_snapshots[-1] if close_snapshots else [-1])
        output.append(data)

    monkeypatch.setattr(helper, "_close_all", recording_close_all)
    monkeypatch.setattr(helper, "_write_stdout", record_output)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name="target.bin",
            max_files=2,
            max_directories=2,
        ),
    )

    assert result == helper.COMPLETE_EXIT
    assert close_snapshots == [[]]
    assert owned_at_write == [[]]
    assert b"".join(output) == (
        b'{"candidates":[{"locator":["nested","target.bin"],"root_index":0},'
        b'{"locator":["fallback.bin"],"root_index":0}],'
        b'"directories":2,"status":"complete","v":1}'
    )


@pytest.mark.parametrize(
    ("depth", "cap", "expected_status", "expected_directories"),
    (
        (0, 1, "complete", 1),
        (1, 1, "limit", 1),
        (1, 2, "complete", 2),
        (2, 2, "limit", 2),
        (2, 3, "complete", 3),
    ),
)
def test_enumeration_directory_limit_is_exact_without_visiting_n_plus_one(
    tmp_path: Path,
    depth: int,
    cap: int,
    expected_status: str,
    expected_directories: int,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    current = root
    for index in range(depth):
        current = current / f"d{index}"
        current.mkdir()

    completed, response = completed_enumeration(
        [root],
        max_files=1,
        max_directories=cap,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response is not None
    assert response["status"] == expected_status
    assert response["directories"] == expected_directories


def test_directory_cap_skips_later_symlink_targets_but_keeps_regular_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    target = root / "00-directory"
    target.mkdir(parents=True)
    for index in range(128):
        (root / f"10-link-{index:03d}").symlink_to(
            target.name,
            target_is_directory=True,
        )
    (root / "zz-regular.bin").write_bytes(b"regular")
    real_scandir = helper.os.scandir
    real_readlink = helper.os.readlink
    readlink_calls: list[str] = []

    class OrderedIterator:
        def __init__(self, fd: int) -> None:
            with real_scandir(fd) as iterator:
                self._names = iter(sorted(entry.name for entry in iterator))

        def __iter__(self) -> OrderedIterator:
            return self

        def __next__(self) -> SimpleNamespace:
            return SimpleNamespace(name=next(self._names))

        def close(self) -> None:
            return None

    def ordered_scandir(fd: int) -> OrderedIterator:
        assert type(fd) is int
        return OrderedIterator(fd)

    def guarded_readlink(
        path: str,
        *,
        dir_fd: int | None = None,
    ) -> str:
        path_string = os.fspath(path)
        if path_string.startswith("10-link-"):
            readlink_calls.append(path_string)
            raise AssertionError("post-cap symlink target was resolved")
        return real_readlink(path_string, dir_fd=dir_fd)

    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "scandir", ordered_scandir)
    monkeypatch.setattr(helper.os, "readlink", guarded_readlink)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=10,
            max_directories=2,
        ),
    )

    assert result == helper.COMPLETE_EXIT
    assert readlink_calls == []
    assert json.loads(b"".join(output)) == {
        "v": 1,
        "status": "limit",
        "directories": 2,
        "candidates": [
            {"root_index": 0, "locator": ["zz-regular.bin"]},
        ],
    }


def test_late_preferred_candidate_displaces_fallback_in_one_traversal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    (root / "fallback.bin").write_bytes(b"fallback")
    nested = root / "nested"
    nested.mkdir()
    (nested / "target.bin").write_bytes(b"target")

    completed, response = completed_enumeration(
        [root],
        target_name="target.bin",
        max_files=1,
        max_directories=2,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response == {
        "v": 1,
        "status": "limit",
        "directories": 2,
        "candidates": [
            {
                "root_index": 0,
                "locator": ["nested", "target.bin"],
            }
        ],
    }


def test_enumeration_hard_item_caps_bound_large_queue_and_candidate_state() -> None:
    assert (
        helper._MAX_ENUMERATION_RESPONSE_OVERHEAD
        + helper._MAX_ENUMERATION_CANDIDATE_BYTES
        == helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_METADATA_BYTES
    )
    request = helper._EnumerationRequest(
        roots=("/grant",),
        target_name=None,
        max_files=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
        max_directories=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
    )
    state = helper._new_enumeration_state(request)
    for index in range(helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS + 1):
        helper._retain_enumeration_candidate(
            state,
            root_index=0,
            locator=(f"candidate-{index}",),
            identity=(1, index),
        )

    assert len(state.fallback) == helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS
    assert state.candidate_limited is True
    assert (
        len(helper._enumeration_response(state))
        <= helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_METADATA_BYTES
    )

    state = helper._new_enumeration_state(request)
    state.directories = 1
    queue: helper.deque[helper._DirectoryWork] = helper.deque()
    queued_bytes = 0
    for index in range(helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS):
        queued_bytes = helper._append_directory_work(
            queue,
            queued_bytes=queued_bytes,
            state=state,
            root_index=0,
            locator=(f"directory-{index}",),
            expected_identity=(1, index),
        )

    assert len(queue) == helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS - 1
    assert state.directory_limited is True
    assert queued_bytes <= helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_METADATA_BYTES

    long_locator = tuple("x" * 255 for _ in range(65))
    state = helper._new_enumeration_state(request)
    helper._retain_enumeration_candidate(
        state,
        root_index=0,
        locator=long_locator,
        identity=(2, 1),
    )
    assert state.preferred == state.fallback == []
    assert state.candidate_limited is True


def test_aggregate_metadata_cap_with_candidates_before_wide_frontier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = helper._EnumerationRequest(
        roots=("/grant",),
        target_name=None,
        max_files=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
        max_directories=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
    )
    candidate_locator = ("candidate-000",)
    frontier_count = 64
    frontier_locator = ("frontier-000",)
    candidate_bytes = helper._encoded_locator_bytes(0, candidate_locator)
    frontier_bytes = (
        helper._encoded_locator_bytes(0, frontier_locator)
        + helper._QUEUED_DIRECTORY_IDENTITY_BYTES
    )
    metadata_budget = candidate_bytes + frontier_count * frontier_bytes
    monkeypatch.setattr(
        helper,
        "_MAX_ENUMERATION_CANDIDATE_BYTES",
        metadata_budget,
    )
    state = helper._new_enumeration_state(request)
    helper._retain_enumeration_candidate(
        state,
        root_index=0,
        locator=candidate_locator,
        identity=(1, 1),
    )
    queue: helper.deque[helper._DirectoryWork] = helper.deque()
    queued_bytes = 0
    for index in range(frontier_count + 1):
        queued_bytes = helper._append_directory_work(
            queue,
            queued_bytes=queued_bytes,
            state=state,
            root_index=0,
            locator=(f"frontier-{index:03d}",),
            expected_identity=(2, index),
        )

    assert len(state.fallback) == 1
    assert len(queue) == frontier_count
    assert state.directory_limited is True
    assert state.queued_directory_encoded_bytes == queued_bytes
    assert (
        helper._candidate_payload_bytes(
            state.candidate_encoded_bytes,
            len(state.preferred) + len(state.fallback),
        )
        + queued_bytes
        == metadata_budget
    )


def test_aggregate_metadata_cap_with_frontier_before_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = helper._EnumerationRequest(
        roots=("/grant",),
        target_name=None,
        max_files=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
        max_directories=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
    )
    frontier_count = 64
    candidate_count = 64
    frontier_bytes = (
        helper._encoded_locator_bytes(0, ("frontier-000",))
        + helper._QUEUED_DIRECTORY_IDENTITY_BYTES
    )
    candidate_bytes = helper._encoded_locator_bytes(0, ("candidate-000",))
    candidate_payload_bytes = helper._candidate_payload_bytes(
        candidate_count * candidate_bytes,
        candidate_count,
    )
    metadata_budget = (
        frontier_count * frontier_bytes + candidate_payload_bytes
    )
    monkeypatch.setattr(
        helper,
        "_MAX_ENUMERATION_CANDIDATE_BYTES",
        metadata_budget,
    )
    state = helper._new_enumeration_state(request)
    queue: helper.deque[helper._DirectoryWork] = helper.deque()
    queued_bytes = 0
    for index in range(frontier_count):
        queued_bytes = helper._append_directory_work(
            queue,
            queued_bytes=queued_bytes,
            state=state,
            root_index=0,
            locator=(f"frontier-{index:03d}",),
            expected_identity=(2, index),
        )
    for index in range(candidate_count + 1):
        helper._retain_enumeration_candidate(
            state,
            root_index=0,
            locator=(f"candidate-{index:03d}",),
            identity=(3, index),
        )

    assert len(queue) == frontier_count
    assert len(state.fallback) == candidate_count
    assert state.candidate_limited is True
    assert state.queued_directory_encoded_bytes == queued_bytes
    assert (
        helper._candidate_payload_bytes(
            state.candidate_encoded_bytes,
            len(state.preferred) + len(state.fallback),
        )
        + queued_bytes
        == metadata_budget
    )


def test_active_directory_locator_remains_charged_during_candidate_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    locator = tuple(
        f"{index}-" + "d" * 118
        for index in range(4)
    )
    active_directory = root
    for component in locator:
        active_directory /= component
        active_directory.mkdir()
    (active_directory / "artifact.bin").write_bytes(b"artifact")
    active_work_bytes = (
        helper._encoded_locator_bytes(0, locator)
        + helper._QUEUED_DIRECTORY_IDENTITY_BYTES
    )
    candidate_bytes = helper._encoded_locator_bytes(
        0,
        (*locator, "artifact.bin"),
    )
    metadata_budget = active_work_bytes + candidate_bytes - 1
    assert candidate_bytes <= metadata_budget
    monkeypatch.setattr(
        helper,
        "_MAX_ENUMERATION_CANDIDATE_BYTES",
        metadata_budget,
    )
    output: list[bytes] = []
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=1,
            max_directories=len(locator) + 1,
        ),
    )

    assert result == helper.COMPLETE_EXIT
    assert json.loads(b"".join(output)) == {
        "v": 1,
        "status": "limit",
        "directories": len(locator) + 1,
        "candidates": [],
    }


def test_oversized_preferred_alias_preserves_existing_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = helper._EnumerationRequest(
        roots=("/grant",),
        target_name="preferred-name-that-is-longer.bin",
        max_files=1,
        max_directories=2,
    )
    state = helper._new_enumeration_state(request)
    queue: helper.deque[helper._DirectoryWork] = helper.deque()
    queued_bytes = helper._append_directory_work(
        queue,
        queued_bytes=0,
        state=state,
        root_index=0,
        locator=("queued-directory",),
        expected_identity=(1, 1),
    )
    identity = (2, 1)
    helper._retain_enumeration_candidate(
        state,
        root_index=0,
        locator=("x",),
        identity=identity,
    )
    fallback = state.fallback[0]
    monkeypatch.setattr(
        helper,
        "_MAX_ENUMERATION_CANDIDATE_BYTES",
        queued_bytes
        + helper._candidate_payload_bytes(state.candidate_encoded_bytes, 1),
    )

    helper._retain_enumeration_candidate(
        state,
        root_index=0,
        locator=(request.target_name,),
        identity=identity,
    )

    assert state.preferred == []
    assert state.fallback == [fallback]
    assert state.retained_file_identities == {identity: fallback}
    assert state.candidate_encoded_bytes == fallback.encoded_bytes
    assert state.queued_directory_encoded_bytes == queued_bytes
    assert state.candidate_limited is True
    queued_work = queue.popleft()
    state.queued_directory_encoded_bytes -= queued_work.encoded_bytes
    assert json.loads(helper._enumeration_response(state)) == {
        "v": 1,
        "status": "limit",
        "directories": 0,
        "candidates": [{"root_index": 0, "locator": ["x"]}],
    }


def test_enumeration_directory_opens_use_required_descriptor_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    nested = root / "nested"
    nested.mkdir(parents=True)
    real_open = helper.os.open
    calls: list[tuple[str, int, int | None]] = []

    def recording_open(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        calls.append((os.fspath(path), flags, dir_fd))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "open", recording_open)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=1,
            max_directories=2,
        ),
    )

    assert result == helper.COMPLETE_EXIT
    assert output
    directory_required = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    assert calls[0][0] == str(root)
    assert calls[0][1] & directory_required == directory_required
    for path, flags, dir_fd in calls[1:]:
        assert dir_fd is not None, path
        assert flags & directory_required == directory_required
        assert flags & os.O_NOFOLLOW == os.O_NOFOLLOW


def test_enumeration_uses_fd_scandir_and_never_direntry_classifiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "artifact.bin").write_bytes(b"artifact")
    real_scandir = helper.os.scandir
    scandir_arguments: list[int] = []

    class PoisonedEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self.name = entry.name

        def is_dir(self, *_args: object, **_kwargs: object) -> bool:
            raise AssertionError("DirEntry.is_dir was used")

        def is_file(self, *_args: object, **_kwargs: object) -> bool:
            raise AssertionError("DirEntry.is_file was used")

        def stat(self, *_args: object, **_kwargs: object) -> os.stat_result:
            raise AssertionError("DirEntry.stat was used")

    class PoisonedIterator:
        def __init__(self, fd: int) -> None:
            self._iterator = real_scandir(fd)

        def __iter__(self) -> PoisonedIterator:
            return self

        def __next__(self) -> PoisonedEntry:
            return PoisonedEntry(next(self._iterator))

        def close(self) -> None:
            self._iterator.close()

    def guarded_scandir(path: int) -> PoisonedIterator:
        assert type(path) is int
        scandir_arguments.append(path)
        return PoisonedIterator(path)

    output: list[bytes] = []
    monkeypatch.setattr(helper.os, "scandir", guarded_scandir)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            target_name=None,
            max_files=2,
            max_directories=2,
        ),
    )

    assert result == helper.COMPLETE_EXIT
    assert len(scandir_arguments) == 2
    assert json.loads(b"".join(output))["candidates"] == [
        {"root_index": 0, "locator": ["nested", "artifact.bin"]}
    ]
