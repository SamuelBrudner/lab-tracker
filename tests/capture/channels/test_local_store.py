"""Check local store scans against operator roots and the saved baseline."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lab_tracker.auth import LOCAL_AUTH_USER_ID
from lab_tracker.bounded_subprocess import BoundedSubprocessExecutor
from lab_tracker.capture_channels.settings import parse_store_scans
from lab_tracker.capture_channels.store_scan import (
    LOCAL_STORE_SCAN_UNSUPPORTED_MESSAGE,
    LocalStoreScanAccess,
    StoreScanError,
    StoreScanResult,
    run_store_scan,
)
from lab_tracker.local_filesystem_authority import LocalFilesystemAuthority
from lab_tracker.local_filesystem_operations import BoundedLocalFilesystemOperations
from lab_tracker.models import StoreKind
from lab_tracker.store_authority_use import (
    FixedStoreAuthoritySnapshotProvider,
    detach_store_authority_binding,
    revalidate_store_authority_binding,
)
from tests.capture.channels.helpers import (
    NOW,
    _configure,
    _notes,
    _project,
    _runtime,
)
from tests.capture.channels.stores import _baselines, _register_bound_store, _scan
from tests.support.store_authority import (
    RecordingSnapshotProvider,
    registry_from_grants,
)


def _touch(path: Path, content: bytes, *, age: timedelta = timedelta(hours=1)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    stamp = (NOW - age).timestamp()
    os.utime(path, (stamp, stamp))


@pytest.fixture()
def local_store(
    client: TestClient, admin_auth_headers: dict[str, str], tmp_path: Path
) -> SimpleNamespace:
    allowed = tmp_path / "allowed"
    root = allowed / "onedrive"
    root.mkdir(parents=True)
    project_id = _project(client, admin_auth_headers, "Store scan project")
    store, grant = _register_bound_store(
        client, project_id=project_id, name="lab-disk", kind=StoreKind.LOCAL_FS, root=str(root)
    )
    _configure(
        client,
        store_scans=json.dumps(
            [
                {
                    "project_id": project_id,
                    "store": "lab-disk",
                    "prefix": "flow",
                    "patterns": ["*.fcs"],
                }
            ]
        ),
    )
    operations = BoundedLocalFilesystemOperations(
        authority=LocalFilesystemAuthority.from_roots([allowed]),
        executor=BoundedSubprocessExecutor(),
    )
    registry = registry_from_grants([grant])
    return SimpleNamespace(
        project_id=project_id,
        root=root,
        allowed=allowed,
        store=store,
        registry=registry,
        access=LocalStoreScanAccess(operations),
        runtime=lambda **overrides: _runtime(
            client,
            **{
                "local_store_access": LocalStoreScanAccess(operations),
                "store_authority_snapshot_provider": FixedStoreAuthoritySnapshotProvider(registry),
                "clock": lambda: NOW,
                **overrides,
            },
        ),
    )


def _scan_with_local_adapter(local_store: SimpleNamespace) -> StoreScanResult:
    """Drive the retained local adapter directly, as dispatch will once .63.5 lands.

    Production refuses ``local_fs`` scans (see the dispatch test below); these
    mechanics tests keep the adapter's listing and hashing contract covered.
    """

    runtime = local_store.runtime()
    [scan] = parse_store_scans(runtime.settings.store_scans, variable="LAB_TRACKER_STORE_SCANS")
    binding = detach_store_authority_binding(local_store.store)
    assert binding is not None
    authority = revalidate_store_authority_binding(local_store.registry, binding)
    assert authority is not None
    with runtime.session_factory() as session:
        return run_store_scan(
            scan,
            authority=authority,
            adapter=local_store.access.adapter(authority.definition.root, deadline_seconds=10.0),
            api=runtime.api_for_session(session),
            actor=runtime.system_actor,
            baselines=runtime.state,
            now=NOW,
            hash_max_bytes=int(runtime.settings.store_scan_hash_max_bytes),
        )


def test_local_store_scans_are_refused_after_revalidation_with_no_host_io(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    local_store: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import lab_tracker.capture_channels.store_scan as store_scan_module

    _touch(local_store.root / "flow" / "present.fcs", b"would be listed")
    events: list[str] = []
    provider = RecordingSnapshotProvider(local_store.registry, events=events)
    scandir_targets: list[object] = []
    real_scandir = os.scandir

    def recording_scandir(target: Any = ".") -> Any:
        scandir_targets.append(target)
        return real_scandir(target)

    def no_local_adapter(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a refused local scan built a local adapter")

    monkeypatch.setattr(os, "scandir", recording_scandir)
    monkeypatch.setattr(store_scan_module.LocalStoreScanAccess, "adapter", no_local_adapter)
    runtime = local_store.runtime(store_authority_snapshot_provider=provider)

    report = _scan(runtime)

    assert report.status == "ran"
    assert report.counts == {"scans_failed": 1}
    assert report.errors == [f"lab-disk/flow: {LOCAL_STORE_SCAN_UNSUPPORTED_MESSAGE}"]
    # The grant was revalidated first, so lifting the refusal after .63.5 is
    # only the adapter dispatch; nothing below the root was enumerated.
    assert provider.calls == 1
    assert scandir_targets == []
    assert _notes(client, admin_auth_headers, local_store.project_id) == []
    assert _baselines(runtime) == {}
    assert str(local_store.root) not in caplog.text
    assert str(local_store.root) not in json.dumps(report.model_dump(mode="json"))


def test_local_store_adapter_baselines_then_stages_new_files_with_sha256(
    client: TestClient, admin_auth_headers: dict[str, str], local_store: SimpleNamespace
) -> None:
    root: Path = local_store.root
    _touch(root / "flow" / "old.fcs", b"already here")

    baseline = _scan_with_local_adapter(local_store)
    assert baseline.baseline_recorded == 1
    assert _notes(client, admin_auth_headers, local_store.project_id) == []

    payload = b"FCS3.1 new acquisition"
    _touch(root / "flow" / "run2" / "new.fcs", payload)
    _touch(root / "flow" / "notes.txt", b"not matched")
    _touch(root / "flow" / "~$lock.fcs", b"office lock file")
    _touch(root / "flow" / "fresh.fcs", b"still being written", age=timedelta(seconds=5))
    outside = local_store.allowed.parent / "outside.fcs"
    outside.write_bytes(b"secret")
    (root / "flow" / "link.fcs").symlink_to(outside)

    second = _scan_with_local_adapter(local_store)

    assert second.created == 1
    assert second.settling == 1
    assert second.hashed == 1
    [note] = _notes(client, admin_auth_headers, local_store.project_id)
    metadata = note["metadata"]
    assert metadata["capture_channel"] == "store_scan"
    assert metadata["evidence_source_uri"] == "store://lab-disk/flow/run2/new.fcs"
    assert metadata["evidence_content_hash"] == hashlib.sha256(payload).hexdigest()
    assert metadata["store_file_size_bytes"] == str(len(payload))
    assert metadata["store_file_modified_at"] == (NOW - timedelta(hours=1)).isoformat()
    # The file's own clock, not the poll time, is the capture clock.
    assert metadata["captured_at"] == metadata["store_file_modified_at"]
    assert "content_hash_pending" not in metadata
    assert note["created_by"] == str(LOCAL_AUTH_USER_ID)
    assert note["created_by_user_id"] is None
    assert note["raw_asset"] is None  # a pointer, never the bytes

    third = _scan_with_local_adapter(local_store)
    assert third.created == 0
    assert third.already_captured == 1


def test_local_store_adapter_marks_large_files_hash_pending(
    client: TestClient, admin_auth_headers: dict[str, str], local_store: SimpleNamespace
) -> None:
    _configure(
        client,
        store_scan_hash_max_bytes=4,
        store_scans=json.dumps(
            [
                {
                    "project_id": local_store.project_id,
                    "store": "lab-disk",
                    "patterns": ["*.fcs"],
                    "include_existing": True,
                }
            ]
        ),
    )
    _touch(local_store.root / "big.fcs", b"more than four bytes")

    result = _scan_with_local_adapter(local_store)

    assert result.hash_pending == 1
    [note] = _notes(client, admin_auth_headers, local_store.project_id)
    assert note["metadata"]["content_hash_pending"] == "True"
    assert "evidence_content_hash" not in note["metadata"]


def test_local_store_adapter_outside_the_operator_roots_is_refused(tmp_path: Path) -> None:
    rogue = tmp_path / "elsewhere"
    rogue.mkdir()
    _touch(rogue / "a.fcs", b"x")
    operations = BoundedLocalFilesystemOperations(
        authority=LocalFilesystemAuthority.from_roots([tmp_path / "allowed"]),
        executor=BoundedSubprocessExecutor(),
    )
    adapter = LocalStoreScanAccess(operations).adapter(str(rogue), deadline_seconds=10.0)

    with pytest.raises(StoreScanError, match="LAB_TRACKER_RESOLVER_ALLOWED_ROOTS"):
        adapter.list(None, include=lambda _locator: True)


class _Listed:
    """A scandir-like context manager over entries captured before a swap."""

    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self._entries = entries

    def __enter__(self) -> _Listed:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def __iter__(self) -> Any:
        return iter(self._entries)


@pytest.mark.parametrize("descriptor_walk", [True, False])
def test_directory_swapped_for_a_symlink_mid_walk_is_not_followed(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    local_store: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    descriptor_walk: bool,
) -> None:
    import lab_tracker.capture_channels.store_scan as store_scan_module

    if descriptor_walk and not store_scan_module._FD_WALK_SUPPORTED:
        pytest.skip("descriptor walking is unavailable on this platform")
    monkeypatch.setattr(store_scan_module, "_FD_WALK_SUPPORTED", descriptor_walk)
    _configure(
        client,
        store_scans=json.dumps(
            [
                {
                    "project_id": local_store.project_id,
                    "store": "lab-disk",
                    "prefix": "flow",
                    "include_existing": True,
                }
            ]
        ),
    )
    flow = local_store.root / "flow"
    _touch(flow / "ok.fcs", b"inside")
    _touch(flow / "sub" / "inside.fcs", b"inside too")
    secrets_dir = local_store.allowed.parent / "secrets"
    _touch(secrets_dir / "private-key.pem", b"-----BEGIN PRIVATE KEY-----")
    flow_identity = os.stat(flow)
    real_scandir = os.scandir
    swapped: list[bool] = []

    def swapping_scandir(target: Any) -> Any:
        iterator = real_scandir(target)
        listing_flow = os.path.samestat(
            os.fstat(target) if isinstance(target, int) else os.stat(target), flow_identity
        )
        if swapped or not listing_flow:
            return iterator
        with iterator:
            entries = list(iterator)
        # The race: after "flow" is listed, "sub" becomes a symlink leading outside.
        (flow / "sub").rename(flow / "sub-moved")
        (flow / "sub").symlink_to(secrets_dir, target_is_directory=True)
        swapped.append(True)
        return _Listed(entries)

    monkeypatch.setattr(os, "scandir", swapping_scandir)

    _scan_with_local_adapter(local_store)

    assert swapped == [True]
    paths = sorted(
        note["metadata"]["store_file_path"]
        for note in _notes(client, admin_auth_headers, local_store.project_id)
    )
    assert paths == ["flow/ok.fcs"]
