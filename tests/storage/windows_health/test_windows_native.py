from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import cast

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _enumerate_request,
    _enumeration_payload,
    _read_request,
    _registered_read_request,
    _request,
)


def _run_real_helper(
    candidate: Path,
    roots: Sequence[Path],
    *extra_args: str,
) -> subprocess.CompletedProcess[bytes]:
    environment = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        helper.LOCAL_FILESYSTEM_REQUEST_ENV: _request(
            str(candidate),
            tuple(str(root) for root in roots),
        ),
    }
    return subprocess.run(  # noqa: S603 - fixed interpreter and helper path
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(helper.__file__).resolve()),
            *extra_args,
        ],
        check=False,
        capture_output=True,
        env=environment,
    )


def _run_real_raw_request(raw: str) -> subprocess.CompletedProcess[bytes]:
    environment = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        helper.LOCAL_FILESYSTEM_REQUEST_ENV: raw,
    }
    return subprocess.run(  # noqa: S603 - fixed interpreter and helper path
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(helper.__file__).resolve()),
        ],
        check=False,
        capture_output=True,
        env=environment,
    )


def _create_windows_junction(junction: Path, target: Path) -> None:
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 0, (
        f"mklink /J failed: stdout={completed.stdout!r} stderr={completed.stderr!r}"
    )


class _PostOpenJunctionRebindApi:
    def __init__(
        self,
        *,
        raced_component: str,
        original: Path,
        moved: Path,
        outside: Path,
    ) -> None:
        self.delegate = helper.CtypesWindowsDirectoryApi()
        self.raced_component = raced_component
        self.original = original
        self.moved = moved
        self.outside = outside
        self.swapped = False
        self.normalized_paths_after_swap: list[str] = []

    def open_root(self, root: str) -> int:
        return self.delegate.open_root(root)

    def open_enumerable_root(self, root: str) -> int:
        return self.delegate.open_enumerable_root(root)

    def open_component(self, parent: int, component: str) -> int:
        handle = self.delegate.open_component(parent, component)
        if component == self.raced_component and not self.swapped:
            self.original.rename(self.moved)
            _create_windows_junction(self.original, self.outside)
            self.swapped = True
        return handle

    def open_enumerable_component(self, parent: int, component: str) -> int:
        handle = self.delegate.open_enumerable_component(parent, component)
        if component == self.raced_component and not self.swapped:
            self.original.rename(self.moved)
            _create_windows_junction(self.original, self.outside)
            self.swapped = True
        return handle

    def open_candidate_component(self, parent: int, component: str) -> int:
        return self.delegate.open_candidate_component(parent, component)

    def file_attributes_and_reparse_tag(self, handle: int) -> tuple[int, int]:
        return self.delegate.file_attributes_and_reparse_tag(handle)

    def read_reparse_point(self, handle: int) -> bytes:
        return self.delegate.read_reparse_point(handle)

    def normalized_dos_path(self, handle: int) -> str:
        path = self.delegate.normalized_dos_path(handle)
        if self.swapped:
            self.normalized_paths_after_swap.append(path)
        return path

    def directory_identity(self, handle: int) -> tuple[int, bytes]:
        return self.delegate.directory_identity(handle)

    def candidate_file_identity(
        self,
        handle: int,
    ) -> tuple[int, bytes] | None:
        return self.delegate.candidate_file_identity(handle)

    def enumerate_directory(
        self,
        handle: int,
    ) -> Iterator[helper._DirectoryEntry]:
        return self.delegate.enumerate_directory(handle)

    def close(self, handle: int) -> None:
        self.delegate.close(handle)


class _PostValidationParentRebindApi:
    def __init__(
        self,
        *,
        original_parent: Path,
        moved_parent: Path,
        outside_parent: Path,
    ) -> None:
        self.delegate = helper.CtypesWindowsDirectoryApi()
        self.original_parent = original_parent
        self.moved_parent = moved_parent
        self.outside_parent = outside_parent
        self.expected_parent_path = os.path.normcase(os.path.realpath(original_parent))
        self.swapped = False
        self.normalized_paths_after_swap: list[str] = []

    def open_root(self, root: str) -> int:
        return self.delegate.open_root(root)

    def open_component(self, parent: int, component: str) -> int:
        return self.delegate.open_component(parent, component)

    def file_attributes_and_reparse_tag(self, handle: int) -> tuple[int, int]:
        return self.delegate.file_attributes_and_reparse_tag(handle)

    def read_reparse_point(self, handle: int) -> bytes:
        return self.delegate.read_reparse_point(handle)

    def normalized_dos_path(self, handle: int) -> str:
        path = self.delegate.normalized_dos_path(handle)
        if not self.swapped and os.path.normcase(path) == self.expected_parent_path:
            self.original_parent.rename(self.moved_parent)
            _create_windows_junction(
                self.original_parent,
                self.outside_parent,
            )
            self.swapped = True
        elif self.swapped:
            self.normalized_paths_after_swap.append(path)
        return path

    def close(self, handle: int) -> None:
        self.delegate.close(handle)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires native Windows handles")
def test_real_helper_accepts_long_unicode_plain_directory_without_output(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "données-🧪"
    for index in range(30):
        directory /= f"niveau-{index:02d}"
    directory.mkdir(parents=True)

    completed = _run_real_helper(directory, (tmp_path,))

    assert completed.returncode == 0
    assert completed.stdout == b""
    assert completed.stderr == b""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires native Windows handles")
def test_real_helper_direct_read_preserves_opaque_binary_stdout(
    tmp_path: Path,
) -> None:
    data = b"\x00windows\r\nopaque\x1a\xff"
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(data)

    completed = _run_real_raw_request(_read_request(str(artifact), str(tmp_path), len(data)))

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stdout == data
    assert completed.stderr == b""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires native Windows handles")
def test_real_helper_registered_nested_read_keeps_binary_stdout_clean(
    tmp_path: Path,
) -> None:
    data = b"\xffregistered\x00\r\n\x1a"
    store = tmp_path / "store"
    nested = store / "nested"
    nested.mkdir(parents=True)
    artifact = nested / "artifact.bin"
    artifact.write_bytes(data)

    completed = _run_real_raw_request(
        _registered_read_request(
            str(store),
            ("nested", "artifact.bin"),
            str(tmp_path),
            len(data),
        )
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stdout == data
    assert completed.stderr == b""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires native Windows handles")
def test_real_helper_enumerates_nested_files_with_canonical_json(
    tmp_path: Path,
) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (tmp_path / "fallback.bin").write_bytes(b"fallback")
    (nested / "artifact.dat").write_bytes(b"preferred")

    completed = _run_real_raw_request(
        _enumerate_request(
            (str(tmp_path),),
            target_name="artifact.dat",
        )
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    rendered = completed.stdout.decode("ascii")
    payload = cast(dict[str, object], json.loads(rendered))
    assert rendered == json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert payload["status"] == "complete"
    candidates = cast(list[dict[str, object]], payload["candidates"])
    assert candidates[0] == {
        "root_index": 0,
        "locator": ["nested", "artifact.dat"],
    }


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows junctions")
def test_native_enumeration_junction_rebind_uses_retained_handle(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    target = allowed / "target"
    target.mkdir(parents=True)
    (target / "inside.bin").write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.bin").write_bytes(b"outside")
    junction = allowed / "junction-raced-after-open"
    moved = tmp_path / "original-enumeration-junction"
    _create_windows_junction(junction, target)
    api = _PostOpenJunctionRebindApi(
        raced_component=junction.name,
        original=junction,
        moved=moved,
        outside=outside,
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _enumerate_request((str(allowed),)),
        api=api,
        output=output,
    )

    payload = _enumeration_payload(output)
    assert result == helper.COMPLETE_EXIT
    assert api.swapped
    assert payload["candidates"] in (
        [
            {
                "root_index": 0,
                "locator": [junction.name, "inside.bin"],
            }
        ],
        [
            {
                "root_index": 0,
                "locator": ["target", "inside.bin"],
            }
        ],
    )
    assert all(
        "outside.bin" not in cast(list[str], candidate["locator"])
        for candidate in cast(list[dict[str, object]], payload["candidates"])
    )


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows junctions")
def test_native_post_open_junction_rebind_uses_retained_handle(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    nested = allowed / "target" / "nested"
    nested.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    junction = allowed / "junction-raced-after-open"
    moved = tmp_path / "original-junction"
    _create_windows_junction(junction, nested.parent)
    api = _PostOpenJunctionRebindApi(
        raced_component=junction.name,
        original=junction,
        moved=moved,
        outside=outside,
    )

    result = helper.inspect_directory_request(
        _request(str(junction / "nested"), (str(allowed),)),
        api=api,
    )

    outside_path = os.path.normcase(os.path.realpath(outside))
    nested_path = os.path.normcase(os.path.realpath(nested))
    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.swapped
    assert api.normalized_paths_after_swap
    assert nested_path in map(os.path.normcase, api.normalized_paths_after_swap)
    assert all(
        os.path.normcase(path) != outside_path
        and not os.path.normcase(path).startswith(outside_path + "\\")
        for path in api.normalized_paths_after_swap
    )


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows junctions")
def test_native_replaced_parent_keeps_child_lookup_on_retained_handle(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    parent = allowed / "parent"
    store = parent / "store"
    store.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "store").mkdir(parents=True)
    moved = allowed / "retained-parent"
    api = _PostValidationParentRebindApi(
        original_parent=parent,
        moved_parent=moved,
        outside_parent=outside,
    )

    result = helper.inspect_directory_request(
        _request(str(store), (str(allowed),)),
        api=api,
    )

    retained_store = os.path.normcase(os.path.realpath(moved / "store"))
    outside_store = os.path.normcase(os.path.realpath(outside / "store"))
    normalized_after_swap = tuple(
        os.path.normcase(path) for path in api.normalized_paths_after_swap
    )
    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.swapped
    assert retained_store in normalized_after_swap
    assert all(
        path != outside_store and not path.startswith(outside_store + "\\")
        for path in normalized_after_swap
    )


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows junctions")
def test_real_helper_accepts_in_root_junction_without_output(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    target = allowed / "target"
    nested = target / "nested"
    nested.mkdir(parents=True)
    junction = allowed / "junction"
    _create_windows_junction(junction, target)

    completed = _run_real_helper(junction / "nested", (allowed,))

    assert completed.returncode == 0
    assert completed.stdout == b""
    assert completed.stderr == b""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows junctions")
def test_real_helper_rejects_escaping_junction_without_output(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    junction = allowed / "junction"
    _create_windows_junction(junction, outside)

    completed = _run_real_helper(junction / "nested", (allowed,))

    assert completed.returncode == 2
    assert completed.stdout == b""
    assert completed.stderr == b""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires a Windows interpreter")
def test_real_helper_protocol_failure_is_output_free(tmp_path: Path) -> None:
    completed = _run_real_helper(tmp_path, (tmp_path,), "unexpected")

    assert completed.returncode == 3
    assert completed.stdout == b""
    assert completed.stderr == b""
