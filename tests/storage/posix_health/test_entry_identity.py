from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import (
    completed_enumeration,
    enumeration_environment,
    registered_read_environment,
    run_raw_helper,
)

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


def test_overlapping_and_alias_roots_deduplicate_directory_identities(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "artifact.bin").write_bytes(b"artifact")
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)

    completed, response = completed_enumeration(
        [root, nested, alias],
        max_files=10,
        max_directories=10,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response is not None
    assert response["status"] == "complete"
    assert response["directories"] == 4
    assert response["candidates"] == [
        {"root_index": 0, "locator": ["nested", "artifact.bin"]}
    ]


def test_directory_and_regular_aliases_stay_in_scope_and_static_loops_skip(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    target_directory = root / "target-directory"
    target_directory.mkdir()
    target = target_directory / "artifact.bin"
    target.write_bytes(b"artifact")
    regular_alias = root / "artifact-alias.bin"
    regular_alias.symlink_to(target)
    directory_alias = root / "directory-alias"
    directory_alias.symlink_to(target_directory, target_is_directory=True)
    self_loop = root / "self-loop"
    self_loop.symlink_to("self-loop", target_is_directory=True)
    parent_loop = root / "parent-loop"
    parent_loop.symlink_to(".", target_is_directory=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"secret")
    escape = root / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    completed, response = completed_enumeration(
        [root],
        max_files=10,
        max_directories=10,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response is not None
    locators = {
        tuple(candidate["locator"])
        for candidate in response["candidates"]  # type: ignore[index]
    }
    assert locators == {("artifact-alias.bin",)}
    assert all("escape" not in locator for locator in locators)
    assert all("self-loop" not in locator for locator in locators)
    assert response["directories"] == 4


def test_regular_aliases_and_hardlinks_deduplicate_by_identity_with_preference(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    target = root / "fallback.bin"
    target.write_bytes(b"artifact")
    hardlink = root / "hardlink.bin"
    os.link(target, hardlink)
    preferred_alias = root / "preferred.bin"
    preferred_alias.symlink_to(target)

    completed, response = completed_enumeration(
        [root],
        target_name="preferred.bin",
        max_files=10,
        max_directories=2,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [
            {"root_index": 0, "locator": ["preferred.bin"]},
        ],
    }


def test_registered_enumeration_retains_store_boundary_and_skips_sibling_escape(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    store = root / "store"
    store.mkdir(parents=True)
    (store / "artifact.bin").write_bytes(b"artifact")
    sibling = root / "sibling"
    sibling.mkdir()
    (sibling / "secret.bin").write_bytes(b"secret")
    escape = store / "escape"
    escape.symlink_to("../sibling", target_is_directory=True)

    completed, response = completed_enumeration(
        [root],
        store_root=store,
        max_files=10,
        max_directories=10,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [
            {"root_index": 0, "locator": ["artifact.bin"]},
        ],
    }


def test_registered_enumeration_uses_retained_store_after_path_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    store = root / "store"
    store.mkdir(parents=True)
    (store / "retained.bin").write_bytes(b"retained")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.bin").write_bytes(b"outside")
    moved = root / "retained-store"
    real_boundary = helper._registered_enumeration_boundary
    replaced = False

    def replacing_boundary(
        request: helper._RegisteredEnumerationRequest,
        owned: list[int],
    ) -> helper._EnumerationBoundary:
        nonlocal replaced
        boundary = real_boundary(request, owned)
        store.rename(moved)
        store.symlink_to(outside, target_is_directory=True)
        replaced = True
        return boundary

    output: list[bytes] = []
    monkeypatch.setattr(
        helper,
        "_registered_enumeration_boundary",
        replacing_boundary,
    )
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        enumeration_environment(
            [str(root)],
            store_root=str(store),
            target_name=None,
            max_files=10,
            max_directories=10,
        ),
    )

    assert result == helper.COMPLETE_EXIT
    assert replaced is True
    assert json.loads(b"".join(output))["candidates"] == [
        {"root_index": 0, "locator": ["retained.bin"]}
    ]


def test_enumeration_skips_fifo_device_and_escaping_device_alias(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    fifo = root / "fifo"
    os.mkfifo(fifo)
    (root / "artifact.bin").write_bytes(b"artifact")
    device_alias = root / "device"
    device_alias.symlink_to("/dev/null")

    completed, response = completed_enumeration(
        [root],
        max_files=10,
        max_directories=10,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response is not None
    assert response["candidates"] == [
        {"root_index": 0, "locator": ["artifact.bin"]}
    ]


def test_non_utf8_posix_name_round_trips_through_ascii_json(tmp_path: Path) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            leaf_fd = os.open(
                b"artifact-\xff.bin",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=root_fd,
            )
        except OSError as exc:
            pytest.skip(f"host filesystem rejects non-UTF-8 names: {exc.errno}")
        os.close(leaf_fd)
    finally:
        os.close(root_fd)

    completed, response = completed_enumeration(
        [root],
        max_files=10,
        max_directories=10,
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert b"\\udcff" in completed.stdout
    assert all(byte < 128 for byte in completed.stdout)
    assert response is not None
    locator = response["candidates"][0]["locator"][0]  # type: ignore[index]
    assert os.fsencode(locator) == b"artifact-\xff.bin"


def test_posix_control_name_is_json_escaped_and_remains_readable(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    name = "artifact\nline.bin"
    data = b"artifact"
    (root / name).write_bytes(data)

    completed, response = completed_enumeration(
        [root],
        target_name=name,
        max_files=1,
        max_directories=1,
    )
    reread = run_raw_helper(
        registered_read_environment(
            str(root),
            [name],
            str(root),
            len(data),
        )
    )

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert b"\\n" in completed.stdout
    assert response is not None
    assert response["candidates"] == [
        {"root_index": 0, "locator": [name]},
    ]
    assert reread.returncode == helper.COMPLETE_EXIT
    assert reread.stdout == data
    assert reread.stderr == b""
