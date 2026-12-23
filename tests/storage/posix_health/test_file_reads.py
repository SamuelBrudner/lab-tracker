from __future__ import annotations

import os
from pathlib import Path

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import (
    read_environment,
    registered_read_environment,
    run_raw_helper,
)

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


def test_direct_regular_file_exact_cap_and_missing_are_finite_and_output_safe(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    candidate = root / "artifact.bin"
    data = b"\x00bounded\xffpayload"
    candidate.write_bytes(data)

    exact = run_raw_helper(
        read_environment(str(candidate), str(root), len(data)),
    )
    missing = run_raw_helper(
        read_environment(str(root / "missing.bin"), str(root), len(data)),
    )

    assert exact.returncode == helper.ACCESSIBLE_EXIT
    assert exact.stdout == data
    assert exact.stderr == b""
    assert missing.returncode == helper.MISSING_EXIT
    assert missing.stdout == b""
    assert missing.stderr == b""


def test_direct_oversize_is_rejected_before_reading_any_bytes(tmp_path: Path) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    candidate = root / "artifact.bin"
    candidate.write_bytes(b"two bytes")

    completed = run_raw_helper(
        read_environment(str(candidate), str(root), len(b"two bytes") - 1),
    )

    assert completed.returncode == helper.FAILED_EXIT
    assert completed.stdout == b""
    assert completed.stderr == b""


@pytest.mark.parametrize("absolute_target", (False, True))
def test_direct_file_aliases_must_remain_inside_operator_grant(
    tmp_path: Path,
    absolute_target: bool,
) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    target = root / "target.bin"
    data = b"inside"
    target.write_bytes(data)
    safe = root / "safe"
    safe.symlink_to(target if absolute_target else target.name)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    escape = root / "escape"
    escape.symlink_to(outside if absolute_target else "../outside.bin")

    safe_result = run_raw_helper(
        read_environment(str(safe), str(root), len(data)),
    )
    escape_result = run_raw_helper(
        read_environment(str(escape), str(root), len(b"outside")),
    )

    assert safe_result.returncode == helper.ACCESSIBLE_EXIT
    assert safe_result.stdout == data
    assert safe_result.stderr == b""
    assert escape_result.returncode == helper.DENIED_EXIT
    assert escape_result.stdout == b""
    assert escape_result.stderr == b""


def test_registered_read_retains_store_as_non_popable_scope(tmp_path: Path) -> None:
    root = tmp_path / "grant"
    store = root / "store"
    target = store / "nested" / "artifact.bin"
    target.parent.mkdir(parents=True)
    data = b"registered"
    target.write_bytes(data)
    safe = store / "safe"
    safe.symlink_to(target.parent, target_is_directory=True)
    sibling = root / "sibling"
    sibling.mkdir()
    (sibling / "secret.bin").write_bytes(b"secret")
    escape = store / "escape"
    escape.symlink_to("../sibling", target_is_directory=True)

    safe_result = run_raw_helper(
        registered_read_environment(
            str(store),
            ["safe", "artifact.bin"],
            str(root),
            len(data),
        ),
    )
    escape_result = run_raw_helper(
        registered_read_environment(
            str(store),
            ["escape", "secret.bin"],
            str(root),
            len(b"secret"),
        ),
    )

    assert safe_result.returncode == helper.ACCESSIBLE_EXIT
    assert safe_result.stdout == data
    assert safe_result.stderr == b""
    assert escape_result.returncode == helper.DENIED_EXIT
    assert escape_result.stdout == b""
    assert escape_result.stderr == b""


def test_registered_store_alias_cannot_escape_operator_grant(tmp_path: Path) -> None:
    root = tmp_path / "grant"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"secret")
    escaped_store = root / "store"
    escaped_store.symlink_to(outside, target_is_directory=True)

    completed = run_raw_helper(
        registered_read_environment(
            str(escaped_store),
            ["secret.bin"],
            str(root),
            len(b"secret"),
        ),
    )

    assert completed.returncode == helper.DENIED_EXIT
    assert completed.stdout == b""
    assert completed.stderr == b""


def test_registered_absolute_alias_uses_retained_store_spelling(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    physical_store = root / "physical-store"
    target = physical_store / "target.bin"
    physical_store.mkdir(parents=True)
    data = b"physical"
    target.write_bytes(data)
    configured_store = root / "configured-store"
    configured_store.symlink_to(physical_store, target_is_directory=True)
    alias = physical_store / "absolute"
    alias.symlink_to(target)

    completed = run_raw_helper(
        registered_read_environment(
            str(configured_store),
            ["absolute"],
            str(root),
            len(data),
        ),
    )

    assert completed.returncode == helper.ACCESSIBLE_EXIT
    assert completed.stdout == data
    assert completed.stderr == b""


def test_registered_store_replacement_cannot_redirect_retained_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "grant"
    store = root / "store"
    store.mkdir(parents=True)
    retained_data = b"retained"
    (store / "artifact.bin").write_bytes(retained_data)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "artifact.bin").write_bytes(b"outside!")
    moved = root / "retained-store"
    real_open = helper.os.open
    replaced = False
    output: list[bytes] = []

    def replacing_open(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal replaced
        path_string = os.fspath(path)
        if path_string == "artifact.bin" and dir_fd is not None and not replaced:
            replaced = True
            store.rename(moved)
            store.symlink_to(outside, target_is_directory=True)
        return real_open(path_string, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(helper.os, "open", replacing_open)
    monkeypatch.setattr(helper, "_write_stdout", output.append)

    result = helper.main(
        ("helper",),
        registered_read_environment(
            str(store),
            ["artifact.bin"],
            str(root),
            len(retained_data),
        ),
    )

    assert result == helper.ACCESSIBLE_EXIT
    assert replaced is True
    assert b"".join(output) == retained_data
