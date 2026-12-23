from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import (
    completed_enumeration,
    environment,
    read_environment,
    run_raw_helper,
)

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


_ORDINARY_MOUNT_ENV = "LAB_TRACKER_TEST_ORDINARY_MOUNT_ROOT"


_BIND_MOUNT_ENV = "LAB_TRACKER_TEST_BIND_MOUNT_ROOT"


def _run_helper(
    candidate: Path,
    roots: list[Path],
) -> subprocess.CompletedProcess[bytes]:
    request = environment(
        os.fspath(candidate),
        [os.fspath(root) for root in roots],
    )
    return run_raw_helper(request)


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root bypasses native directory search permission checks",
)
@pytest.mark.parametrize(
    ("mode", "expected"),
    (
        (stat.S_IXUSR, helper.ACCESSIBLE_EXIT),
        (0, helper.DENIED_EXIT),
    ),
)
def test_native_directory_search_permission_contract(
    tmp_path: Path,
    mode: int,
    expected: int,
) -> None:
    root = tmp_path / "grant"
    candidate = root / "candidate"
    candidate.mkdir(parents=True)
    candidate.chmod(mode)
    try:
        completed = _run_helper(candidate, [root])
    finally:
        candidate.chmod(stat.S_IRWXU)

    assert completed.returncode == expected
    assert completed.stdout == b""
    assert completed.stderr == b""


def test_helper_is_output_free_in_isolated_mode(tmp_path: Path) -> None:
    root = tmp_path / "grant"
    candidate = root / "candidate"
    candidate.mkdir(parents=True)

    completed = _run_helper(candidate, [root])

    assert completed.returncode == helper.ACCESSIBLE_EXIT
    assert completed.stdout == b""
    assert completed.stderr == b""


@pytest.mark.parametrize(
    "environment_name",
    (_ORDINARY_MOUNT_ENV, _BIND_MOUNT_ENV),
)
def test_native_mount_descendant_is_inside_containing_grant(
    environment_name: str,
) -> None:
    configured = os.environ.get(environment_name)
    if configured is None:
        pytest.skip(f"{environment_name} is not configured")
    mount_root = Path(configured)
    assert mount_root.is_absolute()
    assert mount_root.is_dir()
    grant = mount_root.parent
    candidate = Path(tempfile.mkdtemp(prefix=".lab-tracker-health-", dir=mount_root))
    try:
        completed = _run_helper(candidate, [grant])
    finally:
        candidate.rmdir()

    assert completed.returncode == helper.ACCESSIBLE_EXIT
    assert completed.stdout == b""
    assert completed.stderr == b""


@pytest.mark.parametrize(
    "environment_name",
    (_ORDINARY_MOUNT_ENV, _BIND_MOUNT_ENV),
)
def test_native_mount_regular_file_is_readable_inside_containing_grant(
    environment_name: str,
) -> None:
    configured = os.environ.get(environment_name)
    if configured is None:
        pytest.skip(f"{environment_name} is not configured")
    mount_root = Path(configured)
    assert mount_root.is_absolute()
    assert mount_root.is_dir()
    grant = mount_root.parent
    descriptor, raw_candidate = tempfile.mkstemp(
        prefix=".lab-tracker-read-",
        dir=mount_root,
    )
    candidate = Path(raw_candidate)
    data = b"mount bytes"
    try:
        os.write(descriptor, data)
        os.close(descriptor)
        descriptor = -1
        completed = run_raw_helper(
            read_environment(str(candidate), str(grant), len(data)),
        )
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        candidate.unlink()

    assert completed.returncode == helper.ACCESSIBLE_EXIT
    assert completed.stdout == data
    assert completed.stderr == b""


@pytest.mark.parametrize(
    "environment_name",
    (_ORDINARY_MOUNT_ENV, _BIND_MOUNT_ENV),
)
def test_native_mount_descendant_is_enumerated_inside_containing_grant(
    environment_name: str,
) -> None:
    configured = os.environ.get(environment_name)
    if configured is None:
        pytest.skip(f"{environment_name} is not configured")
    mount_root = Path(configured)
    assert mount_root.is_absolute()
    assert mount_root.is_dir()
    grant = mount_root.parent
    descriptor, raw_candidate = tempfile.mkstemp(
        prefix=".lab-tracker-enumerate-",
        dir=mount_root,
    )
    candidate = Path(raw_candidate)
    try:
        os.close(descriptor)
        completed, response = completed_enumeration(
            [grant],
            target_name=candidate.name,
            max_files=1,
            max_directories=helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
        )
    finally:
        candidate.unlink()

    assert completed.returncode == helper.COMPLETE_EXIT
    assert completed.stderr == b""
    assert response is not None
    assert response["candidates"] == [
        {
            "root_index": 0,
            "locator": [mount_root.name, candidate.name],
        }
    ]
