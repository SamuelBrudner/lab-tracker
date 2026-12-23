"""Check remote store scans, grants, file changes and baseline upgrades."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from lab_tracker.bounded_subprocess import ProcessResult
from lab_tracker.capture_channels.common import stable_key
from lab_tracker.capture_channels.dispatch import CaptureRuntime
from lab_tracker.capture_channels.settings import parse_store_scans
from lab_tracker.capture_channels.store_scan import (
    STORE_SCAN_UNAUTHORIZED_MESSAGE,
    scan_key,
)
from lab_tracker.data_store_definition import ValidatedDataStoreDefinition
from lab_tracker.models import DataStore, StoreCapability, StoreKind
from lab_tracker.rclone_remote_policy import RcloneRemotePolicy
from lab_tracker.store_authority_registry import ProjectStoreScope, StoreAuthorityRegistry
from lab_tracker.store_authority_use import (
    FixedStoreAuthoritySnapshotProvider,
)
from tests.capture.channels.helpers import (
    NOW,
    _configure,
    _notes,
    _project,
    _runtime,
)
from tests.capture.channels.stores import (
    _SCAN_CAPABILITIES,
    _baselines,
    _insert_store,
    _register_bound_store,
    _scan,
)
from tests.support.api import TEST_STORE_AUTHORITY_GRANT_ID, install_use_time_store_authority
from tests.support.store_authority import (
    ExplodingSnapshotProvider,
    RecordingSnapshotProvider,
    empty_registry,
    grant_payload,
    registry_from_grants,
)


def _register_store(client: TestClient, project_id: str, **fields: Any) -> DataStore:
    """Insert a legacy, grantless row (as registered before grant bindings existed)."""

    store = DataStore(store_id=uuid4(), project_id=UUID(project_id), **fields)
    _insert_store(client, store)
    return store


class _SwitchingProvider:
    """Return one registry per capture, recording each capture in ``events``."""

    def __init__(self, *registries: StoreAuthorityRegistry, events: list[str]) -> None:
        self._registries = list(registries)
        self.events = events
        self.calls = 0

    def __call__(self) -> StoreAuthorityRegistry:
        self.calls += 1
        self.events.append("snapshot")
        return self._registries.pop(0)


class FakeRclone:
    """A ProcessExecutor fake answering ``rclone lsjson`` and ``rclone cat``."""

    def __init__(
        self,
        listing: list[dict[str, Any]],
        files: dict[str, bytes],
        *,
        events: list[str] | None = None,
    ) -> None:
        self.listing = listing
        self.files = files
        self.calls: list[list[str]] = []
        self.events = events if events is not None else []

    def run(
        self,
        command: Any,
        *,
        deadline: Any,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        stdout_consumer: Callable[[bytes], None] | None = None,
        cwd: Any = None,
        env: Any = None,
    ) -> ProcessResult:
        argv = list(command)
        self.calls.append(argv)
        self.events.append(f"rclone {argv[1]}")
        if argv[1] == "lsjson":
            stdout = json.dumps(self.listing).encode()
            return ProcessResult(0, stdout, len(stdout), 0)
        if argv[1] == "cat":
            payload = self.files[argv[2]]
            assert stdout_consumer is not None and len(payload) <= stdout_limit_bytes
            stdout_consumer(payload)
            return ProcessResult(0, b"", len(payload), 0)
        raise AssertionError(argv)


def _listed(path: str, size: int = 8) -> dict[str, Any]:
    return {"Path": path, "Size": size, "ModTime": "2026-09-27T10:00:00Z", "IsDir": False}


def _rclone_runtime(
    client: TestClient,
    fake: FakeRclone,
    provider: Any,
    *,
    remotes: str = "lab-s3",
    **overrides: Any,
) -> CaptureRuntime:
    return _runtime(
        client,
        process_executor=fake,
        rclone_remote_policy=RcloneRemotePolicy.from_config(remotes),
        store_authority_snapshot_provider=provider,
        clock=lambda: NOW,
        **overrides,
    )


def test_rclone_store_scan_revalidates_then_uses_the_bounded_executor_and_remote_policy(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "S3 project")
    _store, grant = _register_bound_store(
        client, project_id=project_id, name="lab-s3", kind=StoreKind.S3, root="bucket/data"
    )
    _configure(
        client,
        store_scans=json.dumps(
            [
                {
                    "project_id": project_id,
                    "store": "lab-s3",
                    "prefix": "flow",
                    "include_existing": True,
                }
            ]
        ),
    )
    payload = b"s3 object bytes"
    events: list[str] = []
    fake = FakeRclone(
        [
            {
                "Path": "run1/sample.fcs",
                "Size": len(payload),
                "ModTime": "2026-09-27T10:00:00.123456789Z",
                "IsDir": False,
                "Hashes": {"md5": "9e107d9d372bb6826bd81d3542a419d6"},
            }
        ],
        {"lab-s3:bucket/data/flow/run1/sample.fcs": payload},
        events=events,
    )
    base_factory = client.app.state.db_session_factory

    def recording_session_factory() -> Any:
        session = base_factory()
        event.listen(session, "after_rollback", lambda _session: events.append("release"))
        return session

    provider = RecordingSnapshotProvider(
        registry_from_grants([grant]), events=events, marker="snapshot"
    )
    runtime = _rclone_runtime(client, fake, provider, session_factory=recording_session_factory)

    report = _scan(runtime)

    assert report.status == "ran", report.errors
    assert report.counts["created"] == 1
    # The read scope is released, then exactly one snapshot is captured,
    # before the first subprocess.
    assert events[:3] == ["release", "snapshot", "rclone lsjson"]
    assert "rclone cat" in events
    assert provider.calls == 1
    assert fake.calls[0][:2] == ["rclone", "lsjson"]
    assert "--hash" in fake.calls[0] and fake.calls[0][-1] == "lab-s3:bucket/data/flow"
    [note] = _notes(client, admin_auth_headers, project_id)
    metadata = note["metadata"]
    assert metadata["evidence_source_uri"] == "store://lab-s3/flow/run1/sample.fcs"
    assert metadata["store_file_provider_hash_md5"] == "9e107d9d372bb6826bd81d3542a419d6"
    assert metadata["evidence_content_hash"] == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("replacement_time", ["11:00:00", "10:00:00.923", "10:00:00.000000001"])
def test_rewriting_a_store_file_at_the_same_size_captures_each_version_once(
    client: TestClient, admin_auth_headers: dict[str, str], replacement_time: str
) -> None:
    project = _project(client, admin_auth_headers)
    _, grant = _register_bound_store(
        client, project_id=project, name="lab-s3", kind=StoreKind.S3, root="bucket/data"
    )
    scan = {"project_id": project, "store": "lab-s3", "prefix": "flow", "include_existing": True}
    _configure(client, store_scans=json.dumps([scan]))
    original, replacement = b"first123", b"later123"
    path = "lab-s3:bucket/data/flow/read.fcs"
    file = _listed("read.fcs", len(original))
    file["Hashes"] = {"sha256": hashlib.sha256(original).hexdigest()}
    remote = FakeRclone([file], {path: original})
    provider = FixedStoreAuthoritySnapshotProvider(registry_from_grants([grant]))
    runtime = _rclone_runtime(client, remote, provider)

    assert _scan(runtime).counts["created"] == 1
    file["ModTime"] = f"2026-09-27T{replacement_time}Z"
    file["Hashes"] = {"sha256": hashlib.sha256(replacement).hexdigest()}
    remote.files[path] = replacement
    for _ in range(2):
        assert _scan(runtime).status == "ran"
    notes = _notes(client, admin_auth_headers, project)
    assert len(notes) == 2
    assert {n["metadata"]["evidence_source_uri"] for n in notes} == {"store://lab-s3/flow/read.fcs"}
    assert {n["metadata"]["evidence_content_hash"] for n in notes} == {
        hashlib.sha256(data).hexdigest() for data in (original, replacement)
    }
    assert len({n["metadata"]["store_file_modified_at"] for n in notes}) == 2


@pytest.mark.usefixtures("store_grant")
def test_rclone_store_scan_uses_the_apps_startup_snapshot_provider(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Registered S3 project")
    registered = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "lab-s3",
            "kind": "s3",
            "root": "bucket",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert registered.status_code == 201, registered.text
    _configure(
        client,
        store_scans=json.dumps(
            [{"project_id": project_id, "store": "lab-s3", "include_existing": True}]
        ),
    )
    fake = FakeRclone([_listed("a.fcs")], {"lab-s3:bucket/a.fcs": b"12345678"})

    def runtime() -> CaptureRuntime:
        # No provider override: the runtime takes the app's startup provider.
        return _runtime(
            client,
            process_executor=fake,
            rclone_remote_policy=RcloneRemotePolicy.from_config("lab-s3"),
            clock=lambda: NOW,
        )

    granted = _scan(runtime())
    install_use_time_store_authority(client.app, empty_registry())
    revoked = _scan(runtime())

    assert granted.counts["created"] == 1, granted.errors
    assert revoked.counts == {"scans_failed": 1}
    assert revoked.errors == [f"lab-s3/: {STORE_SCAN_UNAUTHORIZED_MESSAGE}"]
    assert [argv[1] for argv in fake.calls] == ["lsjson", "cat"]


def test_rclone_remote_outside_the_allowlist_is_refused(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Unlisted remote")
    _store, grant = _register_bound_store(
        client, project_id=project_id, name="lab-s3", kind=StoreKind.S3, root="bucket"
    )
    _configure(client, store_scans=json.dumps([{"project_id": project_id, "store": "lab-s3"}]))
    fake = FakeRclone([], {})
    runtime = _runtime(
        client,
        process_executor=fake,
        rclone_remote_policy=RcloneRemotePolicy.deny_all(),
        store_authority_snapshot_provider=FixedStoreAuthoritySnapshotProvider(
            registry_from_grants([grant])
        ),
        clock=lambda: NOW,
    )

    report = _scan(runtime)

    # The global allowlist stays a conjunctive ceiling on a valid grant.
    assert report.counts["scans_failed"] == 1
    assert fake.calls == []


def test_rclone_grant_without_bytes_by_path_lists_but_never_streams(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "List-only grant")
    _store, grant = _register_bound_store(
        client,
        project_id=project_id,
        name="lab-s3",
        kind=StoreKind.S3,
        root="bucket",
        capabilities=(StoreCapability.LIST,),
    )
    _configure(
        client,
        store_scans=json.dumps(
            [{"project_id": project_id, "store": "lab-s3", "include_existing": True}]
        ),
    )
    fake = FakeRclone([_listed("a.fcs")], {"lab-s3:bucket/a.fcs": b"12345678"})
    runtime = _rclone_runtime(
        client, fake, FixedStoreAuthoritySnapshotProvider(registry_from_grants([grant]))
    )

    report = _scan(runtime)

    assert report.counts["created"] == 1, report.errors
    assert report.counts["hash_pending"] == 1
    assert [argv[1] for argv in fake.calls] == ["lsjson"]
    [note] = _notes(client, admin_auth_headers, project_id)
    assert note["metadata"]["content_hash_pending"] == "True"


@pytest.mark.parametrize(
    "denial",
    ["legacy", "revoked", "changed_fingerprint", "missing_list", "other_scope"],
)
def test_store_scan_denials_are_opaque_and_perform_no_io(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    denial: str,
) -> None:
    project_id = _project(client, admin_auth_headers, f"Denied scan {denial}")
    capabilities = _SCAN_CAPABILITIES
    if denial == "missing_list":
        capabilities = (StoreCapability.BYTES_BY_PATH, StoreCapability.BYTE_RANGE)
    if denial == "legacy":
        _register_store(client, project_id, name="lab-s3", kind=StoreKind.S3, root="bucket/data")
        store_id = None
        grant: dict[str, object] = {}
    else:
        store, grant = _register_bound_store(
            client,
            project_id=project_id,
            name="lab-s3",
            kind=StoreKind.S3,
            root="bucket/data",
            capabilities=capabilities,
        )
        store_id = store.store_id
    definition = ValidatedDataStoreDefinition.create(
        name="lab-s3", kind=StoreKind.S3, root="bucket/data"
    )
    events: list[str] = []
    provider: Any
    if denial in {"legacy", "missing_list"}:
        # Pure checks on the detached binding deny before any snapshot.
        provider = ExplodingSnapshotProvider()
    elif denial == "revoked":
        provider = RecordingSnapshotProvider(empty_registry(), events=events)
    elif denial == "changed_fingerprint":
        # Same grant ID, widened semantics: the persisted fingerprint is stale.
        provider = RecordingSnapshotProvider(
            registry_from_grants(
                [
                    grant_payload(
                        scope=ProjectStoreScope(UUID(project_id)),
                        definition=definition,
                        capabilities=(*_SCAN_CAPABILITIES, StoreCapability.BYTE_RANGE),
                        grant_id=str(grant["grant_id"]),
                    )
                ]
            ),
            events=events,
        )
    else:
        # The same grant ID now names another project's boundary.
        provider = RecordingSnapshotProvider(
            registry_from_grants(
                [
                    grant_payload(
                        scope=ProjectStoreScope(uuid4()),
                        definition=definition,
                        capabilities=_SCAN_CAPABILITIES,
                        grant_id=str(grant["grant_id"]),
                    )
                ]
            ),
            events=events,
        )
    _configure(
        client,
        store_scans=json.dumps(
            [{"project_id": project_id, "store": "lab-s3", "include_existing": True}]
        ),
    )
    fake = FakeRclone([_listed("a.fcs")], {"lab-s3:bucket/data/a.fcs": b"12345678"})
    runtime = _rclone_runtime(client, fake, provider)

    report = _scan(runtime)

    assert report.status == "ran"
    assert report.counts == {"scans_failed": 1}
    assert report.errors == [f"lab-s3/: {STORE_SCAN_UNAUTHORIZED_MESSAGE}"]
    assert fake.calls == []
    assert events == ([] if denial in {"legacy", "missing_list"} else ["authority"])
    assert _notes(client, admin_auth_headers, project_id) == []
    assert _baselines(runtime) == {}
    if store_id is not None:
        assert str(store_id) not in json.dumps(report.model_dump(mode="json"))
    assert "bucket" not in caplog.text
    assert "bucket" not in json.dumps(report.model_dump(mode="json"))


def _grouped_project(client: TestClient, headers: dict[str, str], name: str) -> tuple[str, str]:
    group = client.post("/groups", json={"name": f"{name} lab"}, headers=headers)
    assert group.status_code == 201, group.text
    group_id = str(group.json()["data"]["group_id"])
    project = client.post("/projects", json={"name": name, "group_id": group_id}, headers=headers)
    assert project.status_code == 201, project.text
    return group_id, str(project.json()["data"]["project_id"])


def test_a_shadowing_project_store_without_a_grant_never_falls_through_to_the_group_store(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    group_id, project_id = _grouped_project(client, admin_auth_headers, "Shadowed scan")
    _group_store, group_grant = _register_bound_store(
        client, group_id=group_id, name="lab-s3", kind=StoreKind.S3, root="group-bucket"
    )
    _configure(
        client,
        store_scans=json.dumps(
            [{"project_id": project_id, "store": "lab-s3", "include_existing": True}]
        ),
    )
    fake = FakeRclone([_listed("a.fcs")], {"lab-s3:group-bucket/a.fcs": b"12345678"})
    registry = registry_from_grants([group_grant])

    inherited = _scan(_rclone_runtime(client, fake, FixedStoreAuthoritySnapshotProvider(registry)))
    assert inherited.counts["created"] == 1, inherited.errors
    assert fake.calls[0][-1] == "lab-s3:group-bucket"

    fake.calls.clear()
    _register_store(client, project_id, name="lab-s3", kind=StoreKind.S3, root="elsewhere")
    shadowed = _scan(_rclone_runtime(client, fake, ExplodingSnapshotProvider()))

    assert shadowed.counts == {"scans_failed": 1}
    assert shadowed.errors == [f"lab-s3/: {STORE_SCAN_UNAUTHORIZED_MESSAGE}"]
    assert fake.calls == []


@pytest.mark.parametrize(
    ("kind", "root"),
    [
        (StoreKind.OBJECT_TABLE, "lab.recordings"),
        (StoreKind.DATABASE, "lab_db"),
        (StoreKind.HTTP, "https://data.example.org/files"),
        (StoreKind.GIT, "https://git.example.org/lab/data.git"),
    ],
)
def test_an_unlistable_store_kind_reports_unsupported_listing_before_any_authority_check(
    client: TestClient, admin_auth_headers: dict[str, str], kind: StoreKind, root: str
) -> None:
    project_id = _project(client, admin_auth_headers, f"Unlistable {kind.value}")
    # Registered without a grant binding; for ``object_table`` and ``database``
    # no binding can be detached at all, yet the kind is still the reason.
    _register_store(client, project_id, name="lab-table", kind=kind, root=root)
    _configure(
        client,
        store_scans=json.dumps(
            [{"project_id": project_id, "store": "lab-table", "include_existing": True}]
        ),
    )
    fake = FakeRclone([], {})

    report = _scan(_rclone_runtime(client, fake, ExplodingSnapshotProvider()))

    assert report.counts == {"scans_failed": 1}
    assert report.errors == [f"lab-table/: Listing is not supported for {kind.value} stores."]
    assert fake.calls == []
    assert _baselines(runtime=client.app.state.capture_runtime) == {}


def _seed_legacy_baseline(runtime: CaptureRuntime, *paths: str) -> str:
    """Record a baseline the way a build before store-ID keys did; return its key."""

    import lab_tracker.capture_channels.store_scan as store_scan_module

    [scan] = parse_store_scans(runtime.settings.store_scans, variable="LAB_TRACKER_STORE_SCANS")
    legacy_key = store_scan_module._legacy_scan_key(scan)
    keys = [
        stable_key("store", scan.store, path, "8", "2026-09-27T10:00:00+00:00") for path in paths
    ]
    runtime.state.path.parent.mkdir(parents=True, exist_ok=True)
    runtime.state.path.write_text(
        json.dumps(
            {
                "version": 1,
                "store_scan_baselines": {legacy_key: {"keys": keys}},
            }
        )
    )
    return legacy_key


def test_a_legacy_name_keyed_baseline_is_adopted_once_without_a_capture_gap(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Upgraded scan")
    store, grant = _register_bound_store(
        client, project_id=project_id, name="lab-s3", kind=StoreKind.S3, root="bucket"
    )
    _configure(client, store_scans=json.dumps([{"project_id": project_id, "store": "lab-s3"}]))
    fake = FakeRclone(
        [_listed("seen.fcs"), _listed("arrived-meanwhile.fcs")],
        {"lab-s3:bucket/arrived-meanwhile.fcs": b"12345678"},
    )
    runtime = _rclone_runtime(
        client, fake, FixedStoreAuthoritySnapshotProvider(registry_from_grants([grant]))
    )
    legacy_key = _seed_legacy_baseline(runtime, "seen.fcs")
    # A capture made after that old baseline also keeps its original note.
    old_key = stable_key("store", "lab-s3", "already.fcs", "8", "2026-09-27T10:00:00+00:00")
    saved = client.post(
        "/notes",
        headers=admin_auth_headers,
        json={"project_id": project_id, "raw_content": "Old capture", "client_capture_id": old_key},
    )
    assert saved.status_code == 201
    fake.listing.append({**_listed("already.fcs"), "ModTime": "2026-09-27T10:00:00.123Z"})

    report = _scan(runtime)

    # The pre-upgrade baseline still holds: only the file that arrived since
    # the last pre-upgrade poll is staged, and nothing is silently absorbed.
    assert report.counts["baseline_recorded"] == 0, report.errors
    assert report.counts["created"] == 1
    assert _scan(runtime).counts["created"] == 0
    notes = _notes(client, admin_auth_headers, project_id)
    assert len(notes) == 2
    [note] = [n for n in notes if n["note_id"] != saved.json()["data"]["note_id"]]
    assert note["metadata"]["store_file_path"] == "arrived-meanwhile.fcs"
    baselines = _baselines(runtime)
    assert legacy_key not in baselines
    [adopted_key] = baselines
    assert adopted_key == scan_key(
        parse_store_scans(runtime.settings.store_scans, variable="X")[0], store_id=store.store_id
    )


def test_a_name_resolving_to_a_new_registration_records_a_fresh_baseline(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    group_id, project_id = _grouped_project(client, admin_auth_headers, "Rebound scan")
    group_store, group_grant = _register_bound_store(
        client,
        group_id=group_id,
        name="lab-s3",
        kind=StoreKind.S3,
        root="group-bucket",
        grant_id="group-scan",
    )
    _configure(client, store_scans=json.dumps([{"project_id": project_id, "store": "lab-s3"}]))
    fake = FakeRclone([_listed("group-file.fcs")], {})
    first_runtime = _rclone_runtime(
        client, fake, FixedStoreAuthoritySnapshotProvider(registry_from_grants([group_grant]))
    )
    legacy_key = _seed_legacy_baseline(first_runtime, "group-file.fcs")

    first = _scan(first_runtime)
    # The group store adopts the pre-upgrade baseline, and the legacy entry goes.
    assert first.counts["baseline_recorded"] == 0, first.errors
    assert first.counts["created"] == 0
    assert legacy_key not in _baselines(first_runtime)
    fake.listing.append(_listed("run.csv"))
    fake.files["lab-s3:group-bucket/run.csv"] = b"group123"
    assert _scan(first_runtime).counts["created"] == 1
    [original] = _notes(client, admin_auth_headers, project_id)

    # The project now registers its own "lab-s3" under a different grant; the
    # name resolves to that registration from here on.
    project_store, project_grant = _register_bound_store(
        client,
        project_id=project_id,
        name="lab-s3",
        kind=StoreKind.S3,
        root="project-bucket",
        grant_id="project-scan",
    )
    fake.listing = [_listed("existing-1.fcs"), _listed("existing-2.fcs")]
    runtime = _rclone_runtime(
        client,
        fake,
        FixedStoreAuthoritySnapshotProvider(registry_from_grants([group_grant, project_grant])),
    )

    second = _scan(runtime)

    # Files already in the newly resolved store are baselined, not staged as
    # new under the previous registration's (or the adopted legacy) baseline.
    assert second.counts["baseline_recorded"] == 2, second.errors
    assert second.counts.get("created", 0) == 0
    assert fake.calls[-1][-1] == "lab-s3:project-bucket"
    assert _notes(client, admin_auth_headers, project_id) == [original]
    assert legacy_key not in _baselines(runtime)
    assert len(_baselines(runtime)) == 2
    assert group_store.store_id != project_store.store_id

    fake.listing.append(_listed("run.csv"))
    fake.files["lab-s3:project-bucket/run.csv"] = b"other123"
    assert _scan(runtime).counts["created"] == 1
    assert _scan(runtime).counts["created"] == 0
    notes = _notes(client, admin_auth_headers, project_id)
    assert len(notes) == 2
    assert {n["metadata"]["evidence_content_hash"] for n in notes} == {
        hashlib.sha256(data).hexdigest() for data in (b"group123", b"other123")
    }


def test_each_scan_captures_one_point_in_time_snapshot(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Point-in-time scans")
    _store, grant = _register_bound_store(
        client, project_id=project_id, name="lab-s3", kind=StoreKind.S3, root="bucket"
    )
    _configure(
        client,
        store_scans=json.dumps(
            [
                {"project_id": project_id, "store": "lab-s3", "prefix": "first"},
                {"project_id": project_id, "store": "lab-s3", "prefix": "second"},
            ]
        ),
    )
    events: list[str] = []
    fake = FakeRclone([_listed("a.fcs")], {}, events=events)
    # Revocation becomes visible between the two scans of one run.
    provider = _SwitchingProvider(registry_from_grants([grant]), empty_registry(), events=events)

    report = _scan(_rclone_runtime(client, fake, provider))

    assert provider.calls == 2
    assert events == ["snapshot", "rclone lsjson", "snapshot"]
    assert fake.calls[0][-1] == "lab-s3:bucket/first"
    assert report.counts["scans_run"] == 1
    assert report.counts["scans_failed"] == 1
    assert report.errors == [f"lab-s3/second: {STORE_SCAN_UNAUTHORIZED_MESSAGE}"]
