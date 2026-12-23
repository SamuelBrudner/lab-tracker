import hashlib
import time
from datetime import datetime, timezone

import pytest

import lab_tracker.artifact_resolution as artifact_resolution
from lab_tracker.artifact_resolution import (
    LocalFilesystemResolver,
    RcloneResolver,
    RecoveryPolicy,
    ResolutionStatus,
    ResolvedArtifact,
    ResolverRegistry,
)
from lab_tracker.artifact_resolution_limits import (
    MAX_INLINE_ARTIFACT_BYTES,
    ArtifactContentBoundsError,
)
from lab_tracker.local_filesystem_ports import (
    DirectLocalRegularFileTarget,
    LocalRegularFileReadOutcome,
    LocalRegularFileReadResult,
    RegisteredLocalRegularFileTarget,
)
from lab_tracker.local_resolution_budget import (
    LocalResolutionBudget,
    LocalResolutionLimits,
)
from lab_tracker.models import ExternalArtifactReference, StoreKind
from tests.artifacts.resolution.helpers import (
    _CallbackLocalFileReader,
    _clean_local_read,
    _complete_local_read,
    _fake_git_runner,
    _fake_rclone_runner,
    _FalseyLocalPathPolicy,
    _git_resolver,
    _local_ref,
    _local_store_target,
    _rclone_policy,
    _safe_http_resolver,
    _sha256,
    _store_proof,
    _terminal_local_read,
    _write,
)


def test_local_resolver_verifies_matching_file(tmp_path):
    data = b"differential expression results"
    path = _write(tmp_path, "result.txt", data)
    resolver = LocalFilesystemResolver()

    result = resolver.resolve(_local_ref(path, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.is_verified is True
    assert result.content == data
    assert result.size_bytes == len(data)
    assert result.truncated is False
    assert result.observed_hash == _sha256(data)
    assert result.content_type == "text/plain"


def test_local_resolver_accepts_bare_hex_hash(tmp_path):
    data = b"plate map"
    path = _write(tmp_path, "plate.csv", data)
    bare = hashlib.sha256(data).hexdigest()

    result = LocalFilesystemResolver().resolve(_local_ref(path, bare))

    assert result.status is ResolutionStatus.VERIFIED


def test_local_resolver_reports_drift_on_hash_mismatch(tmp_path):
    path = _write(tmp_path, "result.txt", b"actual content")
    stale = _sha256(b"what the graph recorded")

    result = LocalFilesystemResolver().resolve(_local_ref(path, stale))

    assert result.status is ResolutionStatus.DRIFTED
    assert result.is_verified is False
    assert result.observed_hash == _sha256(b"actual content")
    assert result.content is None
    assert result.returned_bytes == 0
    assert result.detail is not None


def test_local_resolver_missing_file_is_unresolved(tmp_path):
    missing = tmp_path / "gone.txt"
    ref = ExternalArtifactReference(
        source_system="local",
        uri=missing.as_uri(),
        content_hash=_sha256(b"x"),
    )

    result = LocalFilesystemResolver().resolve(ref)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert "not found" in (result.detail or "").lower()


def test_local_resolver_unverifiable_algorithm_is_unresolved(tmp_path):
    data = b"datalad managed"
    path = _write(tmp_path, "annex.bin", data)

    result = LocalFilesystemResolver().resolve(_local_ref(path, "datalad-key:MD5E-s4--abc"))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert "datalad-key" in (result.detail or "")


def test_local_resolver_respects_allowed_roots(tmp_path):
    allowed = tmp_path / "store"
    allowed.mkdir()
    outside = _write(tmp_path, "secret.txt", b"should not be readable")
    resolver = LocalFilesystemResolver(allowed_roots=[allowed])

    result = resolver.resolve(_local_ref(outside, _sha256(b"should not be readable")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "authorized" in (result.detail or "").lower()
    assert result.content is None


def test_local_resolver_allows_paths_within_roots(tmp_path):
    allowed = tmp_path / "store"
    allowed.mkdir()
    data = b"inside the store"
    inside = _write(allowed, "a.txt", data)

    result = LocalFilesystemResolver(allowed_roots=[allowed]).resolve(
        _local_ref(inside, _sha256(data))
    )

    assert result.status is ResolutionStatus.VERIFIED


def test_local_resolver_reads_and_recovers_only_within_falsey_policy_roots(tmp_path):
    root = tmp_path / "selected"
    root.mkdir()
    data = b"explicit local authority"
    inside = _write(root, "authorized.txt", data)
    outside = _write(tmp_path, "outside.txt", b"outside")
    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        path_policy=_FalseyLocalPathPolicy([root]),
        recovery=RecoveryPolicy(enabled=True),
    )
    ref = _local_ref(inside, _sha256(data))
    result = resolver.resolve(ref)
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    denied = resolver.resolve(_local_ref(outside, _sha256(b"outside")))
    assert denied.status is ResolutionStatus.UNRESOLVED
    assert denied.content is None
    inside.rename(root / "moved.txt")
    recovered = resolver.resolve(ref)
    assert recovered.status is ResolutionStatus.VERIFIED
    assert recovered.content == data
    missing = resolver.resolve(_local_ref(inside, _sha256(b"outside")))
    assert missing.status is ResolutionStatus.UNRESOLVED
    assert missing.content is None


def test_local_resolver_hashes_opened_stream_without_reopening_path(tmp_path):
    recorded = b"descriptor-owned recorded bytes"
    replacement = b"replacement pathname bytes"
    path = _write(tmp_path, "artifact.bin", recorded)

    def read_from_retained_handle(target, budget, stdout_consumer):
        assert type(target) is DirectLocalRegularFileTarget
        assert target.candidate == str(path)
        path.write_bytes(replacement)
        return _complete_local_read(recorded, budget, stdout_consumer)

    reader = _CallbackLocalFileReader(read_from_retained_handle)
    result = LocalFilesystemResolver(file_reader=reader).resolve(
        _local_ref(path, _sha256(recorded))
    )

    assert len(reader.calls) == 1
    assert path.read_bytes() == replacement
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == recorded


def test_local_resolver_operational_read_failure_is_static(tmp_path):
    path = tmp_path / "sensitive-name.bin"

    def fail_read(target, budget, stdout_consumer):
        assert type(target) is DirectLocalRegularFileTarget
        assert target.candidate == str(path)
        return _terminal_local_read(budget, stdout_consumer)

    result = LocalFilesystemResolver(file_reader=_CallbackLocalFileReader(fail_read)).resolve(
        _local_ref(path, _sha256(b"x"))
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert str(path) not in (result.detail or "")


def test_local_resolver_terminally_aborts_after_late_clean_reader_result(tmp_path):
    data = b"x"
    path = _write(tmp_path, "artifact.bin", data)
    seen_budgets: list[LocalResolutionBudget] = []

    def return_after_deadline(_target, budget, stdout_consumer):
        seen_budgets.append(budget)
        result = _complete_local_read(data, budget, stdout_consumer)
        time.sleep(0.02)
        return result

    result = LocalFilesystemResolver(
        file_reader=_CallbackLocalFileReader(return_after_deadline),
        limits=LocalResolutionLimits(max_read_bytes=4, deadline_seconds=0.001),
    ).resolve(_local_ref(path, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(seen_budgets) == 1
    assert seen_budgets[0].remaining_bytes == 0
    assert seen_budgets[0].terminal is True


@pytest.mark.parametrize("failure", ["exception", "malformed", "count-mismatch"])
def test_local_resolver_terminally_aborts_ambiguous_reader_endings(
    failure,
    tmp_path,
):
    data = b"x"
    path = _write(tmp_path, "artifact.bin", data)
    seen_budgets: list[LocalResolutionBudget] = []

    def ambiguous_reader(_target, budget, stdout_consumer):
        seen_budgets.append(budget)
        _complete_local_read(data, budget, stdout_consumer)
        if failure == "exception":
            raise RuntimeError("private reader detail")
        if failure == "malformed":
            return object()
        return LocalRegularFileReadResult(LocalRegularFileReadOutcome.COMPLETE, 0)

    result = LocalFilesystemResolver(
        file_reader=_CallbackLocalFileReader(ambiguous_reader),
        limits=LocalResolutionLimits(max_read_bytes=4),
    ).resolve(_local_ref(path, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(seen_budgets) == 1
    assert seen_budgets[0].remaining_bytes == 0
    assert seen_budgets[0].terminal is True


def test_local_resolver_terminally_aborts_complete_postprocessing_failure(
    tmp_path,
    monkeypatch,
):
    data = b"x"
    path = _write(tmp_path, "artifact.bin", data)
    seen_budgets: list[LocalResolutionBudget] = []

    def complete_reader(_target, budget, stdout_consumer):
        seen_budgets.append(budget)
        return _complete_local_read(data, budget, stdout_consumer)

    def fail_content_type(_path):
        raise RuntimeError("private postprocessing detail")

    monkeypatch.setattr(artifact_resolution.mimetypes, "guess_type", fail_content_type)
    result = LocalFilesystemResolver(
        file_reader=_CallbackLocalFileReader(complete_reader),
        limits=LocalResolutionLimits(max_read_bytes=4),
    ).resolve(_local_ref(path, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(seen_budgets) == 1
    assert seen_budgets[0].remaining_bytes == 0
    assert seen_budgets[0].terminal is True


def test_local_resolver_terminally_aborts_before_propagating_base_exception(tmp_path):
    class FatalReaderSignal(BaseException):
        pass

    data = b"x"
    path = _write(tmp_path, "artifact.bin", data)
    seen_budgets: list[LocalResolutionBudget] = []
    signal = FatalReaderSignal()

    def abort_reader(_target, budget, stdout_consumer):
        seen_budgets.append(budget)
        _complete_local_read(data, budget, stdout_consumer)
        raise signal

    resolver = LocalFilesystemResolver(
        file_reader=_CallbackLocalFileReader(abort_reader),
        limits=LocalResolutionLimits(max_read_bytes=4),
    )

    with pytest.raises(FatalReaderSignal) as caught:
        resolver.resolve(_local_ref(path, _sha256(data)))

    assert caught.value is signal
    assert len(seen_budgets) == 1
    assert seen_budgets[0].remaining_bytes == 0
    assert seen_budgets[0].terminal is True


@pytest.mark.parametrize(
    "outcome",
    [LocalRegularFileReadOutcome.DENIED, LocalRegularFileReadOutcome.FAILED],
)
def test_local_resolver_only_recovers_after_missing(outcome, tmp_path, monkeypatch):
    path = tmp_path / "artifact.bin"

    def fail_without_missing(_target, budget, stdout_consumer):
        if outcome is LocalRegularFileReadOutcome.DENIED:
            return _clean_local_read(outcome, budget)
        return _terminal_local_read(budget, stdout_consumer)

    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=_CallbackLocalFileReader(fail_without_missing),
    )

    def unexpected_recovery(*_args, **_kwargs):
        raise AssertionError("non-missing failure started recovery")

    monkeypatch.setattr(resolver, "_recover_by_hash", unexpected_recovery)

    result = resolver.resolve(_local_ref(path, _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_local_resolver_denied_detail_covers_in_root_unsupported_target(tmp_path):
    path = tmp_path / "directory"
    path.mkdir()

    result = LocalFilesystemResolver(allowed_roots=[tmp_path]).resolve(
        _local_ref(path, _sha256(b"x"))
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == ("Local artifact is not an authorized readable regular file.")


def test_local_resolver_honors_broker_denial_for_an_outside_candidate(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = _write(tmp_path, "outside.bin", b"secret")

    def deny_outside(target, budget, _stdout_consumer):
        assert type(target) is DirectLocalRegularFileTarget
        assert target.candidate == str(outside)
        return _clean_local_read(LocalRegularFileReadOutcome.DENIED, budget)

    reader = _CallbackLocalFileReader(deny_outside)
    resolver = LocalFilesystemResolver(
        allowed_roots=[allowed],
        file_reader=reader,
    )

    result = resolver.resolve(_local_ref(outside, _sha256(b"secret")))

    assert len(reader.calls) == 1
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == ("Local artifact is not an authorized readable regular file.")
    assert result.content is None


def test_local_resolver_truncates_payload_but_still_verifies(tmp_path):
    data = b"abcdefghij"  # 10 bytes
    path = _write(tmp_path, "big.bin", data)

    result = LocalFilesystemResolver().resolve(_local_ref(path, _sha256(data)), max_bytes=4)

    assert result.status is ResolutionStatus.VERIFIED  # full file hashed
    assert result.content == b"abcd"
    assert result.truncated is True
    assert result.size_bytes == 10
    assert result.returned_bytes == 4


def test_local_resolver_withholds_truncated_payload_when_hash_drifts(tmp_path):
    data = b"abcdefghij"
    path = _write(tmp_path, "drifted-big.bin", data)

    result = LocalFilesystemResolver().resolve(
        _local_ref(path, _sha256(b"recorded bytes")),
        max_bytes=4,
    )

    assert result.status is ResolutionStatus.DRIFTED
    assert result.observed_hash == _sha256(data)
    assert result.content is None
    assert result.returned_bytes == 0
    assert result.truncated is True
    assert result.size_bytes == len(data)


def test_local_resolver_returns_byte_range_slice(tmp_path):
    data = b"0123456789"
    path = _write(tmp_path, "ranged.bin", data)

    result = LocalFilesystemResolver().resolve(_local_ref(path, _sha256(data)), byte_range=(2, 5))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"234"
    assert result.truncated is True
    assert result.size_bytes == 10


def test_local_resolver_caps_a_requested_byte_range_while_hashing_the_full_file(
    tmp_path,
):
    data = b"0123456789"
    path = _write(tmp_path, "capped-range.bin", data)

    result = LocalFilesystemResolver().resolve(
        _local_ref(path, _sha256(data)),
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)
    assert result.truncated is True


def test_scoped_local_resolver_caps_a_requested_byte_range_and_verifies(tmp_path):
    data = b"0123456789"
    store_root = tmp_path / "store"
    store_root.mkdir()
    _write(store_root, "artifact.bin", data)
    target = _local_store_target(
        _store_proof(StoreKind.LOCAL_FS, str(store_root)),
        "artifact.bin",
        _sha256(data),
    )

    result = LocalFilesystemResolver(allowed_roots=[tmp_path]).resolve_within_root(
        target,
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)
    assert result.uri == target.logical_reference.uri


@pytest.mark.parametrize(
    ("chunks", "max_bytes", "byte_range", "expected_content", "truncated"),
    (
        ((b"012", b"345", b"6789"), 4, None, b"0123", True),
        ((b"012", b"345", b"6789"), 3, (2, 8), b"234", True),
        ((b"01234", b"56789"), 3, (4, 7), b"456", True),
        ((b"012", b"345", b"6789"), 4, (8, 20), b"89", True),
        ((b"0123",), 4, (8, 10), b"", True),
        ((b"012", b"345"), 4, (3, 3), b"", True),
        ((b"0123",), 4, (4, 4), b"", True),
        ((b"012", b"345"), 8, (0, 8), b"012345", False),
        ((b"", b"012345"), 8, None, b"012345", False),
        ((), 4, None, b"", False),
    ),
)
def test_hash_collector_chunk_range_and_cap_matrix(
    chunks,
    max_bytes,
    byte_range,
    expected_content,
    truncated,
):
    data = b"".join(chunks)

    content, total, was_truncated, observed = artifact_resolution._hash_and_collect(
        chunks,
        algorithm="sha256",
        max_bytes=max_bytes,
        window=byte_range,
    )

    assert content == expected_content
    assert total == len(data)
    assert was_truncated is truncated
    assert observed == _sha256(data)


def test_hash_collector_hashes_beyond_the_selected_view_and_honors_fetch_cap():
    collector = artifact_resolution._HashCollector(
        algorithm="sha256",
        max_bytes=1,
        window=(2, 8),
        max_total=5,
    )

    collector.consume(b"012")
    with pytest.raises(artifact_resolution._FetchTooLarge):
        collector.consume(b"345")


def test_local_resolver_withholds_byte_range_when_hash_drifts(tmp_path):
    data = b"0123456789"
    path = _write(tmp_path, "drifted-range.bin", data)

    result = LocalFilesystemResolver().resolve(
        _local_ref(path, _sha256(b"recorded bytes")),
        byte_range=(2, 5),
    )

    assert result.status is ResolutionStatus.DRIFTED
    assert result.observed_hash == _sha256(data)
    assert result.content is None
    assert result.returned_bytes == 0
    assert result.truncated is True
    assert result.size_bytes == len(data)
    assert result.detail == "Recomputed hash does not match content_hash."


def test_capped_range_withholds_content_when_drift_occurs_after_retention(tmp_path):
    recorded = b"0123456789"
    actual = b"012345678X"
    path = _write(tmp_path, "late-drift-range.bin", actual)

    result = LocalFilesystemResolver().resolve(
        _local_ref(path, _sha256(recorded)),
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.DRIFTED
    assert result.observed_hash == _sha256(actual)
    assert result.content is None
    assert result.returned_bytes == 0
    assert result.truncated is True
    assert result.size_bytes == len(actual)


def test_local_resolver_rejects_invalid_byte_range(tmp_path):
    data = b"0123456789"
    path = _write(tmp_path, "ranged.bin", data)

    with pytest.raises(
        ArtifactContentBoundsError,
        match="greater than or equal to byte_start",
    ):
        LocalFilesystemResolver().resolve(_local_ref(path, _sha256(data)), byte_range=(5, 2))


@pytest.mark.parametrize("invalid_max_bytes", [True, None])
def test_all_concrete_resolver_entrypoints_reject_invalid_views_before_io(
    tmp_path,
    monkeypatch,
    invalid_max_bytes,
):
    reference = ExternalArtifactReference(
        source_system="custom",
        uri="secret://artifact",
        content_hash=_sha256(b"artifact"),
    )
    local = LocalFilesystemResolver()
    http, http_client, dns = _safe_http_resolver()
    rclone_runner = _fake_rclone_runner(size_bytes=1, body=b"x")
    rclone = RcloneResolver(
        runner=rclone_runner,
        remote_policy=_rclone_policy("remote"),
    )
    git_runner = _fake_git_runner(blob=b"x")
    git = _git_resolver(runner=git_runner, cache_root=tmp_path)

    def unexpected_local_parse(_uri):
        raise AssertionError("invalid view reached local path parsing")

    monkeypatch.setattr(
        artifact_resolution,
        "native_local_path_from_uri",
        unexpected_local_parse,
    )

    for call in (
        lambda: local.resolve(reference, max_bytes=invalid_max_bytes),
        lambda: http.resolve(reference, max_bytes=invalid_max_bytes),
        lambda: rclone.resolve(reference, max_bytes=invalid_max_bytes),
        lambda: git.resolve(reference, max_bytes=invalid_max_bytes),
        lambda: local.resolve_within_root(object(), max_bytes=invalid_max_bytes),
        lambda: http.resolve_within_http_store(object(), max_bytes=invalid_max_bytes),
        lambda: rclone.resolve_within_rclone_store(object(), max_bytes=invalid_max_bytes),
        lambda: git.resolve_within_git_store(object(), max_bytes=invalid_max_bytes),
    ):
        with pytest.raises(ArtifactContentBoundsError):
            call()

    assert http_client.calls == []
    assert dns.calls == []
    assert rclone_runner.calls == []
    assert git_runner.calls == []
    assert list(tmp_path.iterdir()) == []


def test_local_resolver_can_resolve_by_source_system_and_scheme(tmp_path):
    path = _write(tmp_path, "a.txt", b"x")
    resolver = LocalFilesystemResolver()

    by_scheme = ExternalArtifactReference(
        source_system="anything", uri=path.as_uri(), content_hash=_sha256(b"x")
    )
    by_source = ExternalArtifactReference(
        source_system="local_fs", uri="https://example.com/a", content_hash=_sha256(b"x")
    )
    neither = ExternalArtifactReference(
        source_system="s3", uri="s3://bucket/key", content_hash=_sha256(b"x")
    )

    assert resolver.can_resolve(by_scheme) is True
    assert resolver.can_resolve(by_source) is True
    assert resolver.can_resolve(neither) is False


def test_local_store_scope_rejects_static_link_escape_but_allows_safe_link(
    tmp_path,
):
    store_root = tmp_path / "store"
    store_root.mkdir()
    in_store = _write(store_root, "in-store.bin", b"inside")
    outside = _write(tmp_path, "outside.bin", b"outside")
    safe_link = store_root / "safe-link.bin"
    escape_link = store_root / "escape-link.bin"
    try:
        safe_link.symlink_to(in_store)
        escape_link.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"file symlinks are unavailable: {exc}")

    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    resolver = ResolverRegistry([LocalFilesystemResolver(allowed_roots=[tmp_path])])

    safe = resolver.resolve_local_store(
        _local_store_target(proof, safe_link.name, _sha256(b"inside"))
    )
    escaped = resolver.resolve_local_store(
        _local_store_target(proof, escape_link.name, _sha256(b"outside"))
    )

    assert safe.status is ResolutionStatus.VERIFIED
    assert safe.content == b"inside"
    assert safe.uri == f"store://store/{safe_link.name}"
    assert escaped.status is ResolutionStatus.UNRESOLVED
    assert escaped.content is None
    assert str(outside) not in (escaped.detail or "")


def test_local_store_recovery_never_searches_global_sibling(tmp_path):
    store_root = tmp_path / "store"
    sibling_root = tmp_path / "sibling"
    store_root.mkdir()
    sibling_root.mkdir()
    data = b"same content outside registered store"
    _write(sibling_root, "moved.bin", data)
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "missing.bin", _sha256(data))
    registry = ResolverRegistry(
        [
            LocalFilesystemResolver(
                allowed_roots=[tmp_path],
                recovery=RecoveryPolicy(enabled=True),
            )
        ]
    )

    result = registry.resolve_local_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None


def test_local_store_recovery_can_find_match_inside_same_store(tmp_path):
    store_root = tmp_path / "store"
    store_root.mkdir()
    data = b"same content moved within registered store"
    moved = _write(store_root, "moved.bin", data)
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "missing.bin", _sha256(data))
    registry = ResolverRegistry(
        [
            LocalFilesystemResolver(
                allowed_roots=[tmp_path],
                recovery=RecoveryPolicy(enabled=True),
            )
        ]
    )

    result = registry.resolve_local_store(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.uri == "store://store/missing.bin"
    assert result.source_system == "store"
    assert result.detail == (
        "Recovered within registered local store (differs from reference locator)."
    )
    assert str(moved) not in (result.detail or "")


def test_scoped_reader_receives_exact_store_target_and_retained_handle_bytes(tmp_path):
    store_root = tmp_path / "store"
    store_root.mkdir()
    recorded = b"descriptor-owned store bytes"
    replacement = b"replacement pathname bytes"
    path = _write(store_root, "artifact.bin", recorded)
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, path.name, _sha256(recorded))

    def read_from_registered_handle(target, budget, stdout_consumer):
        assert type(target) is RegisteredLocalRegularFileTarget
        assert target.store_root == str(store_root)
        assert target.locator == ("artifact.bin",)
        path.write_bytes(replacement)
        return _complete_local_read(recorded, budget, stdout_consumer)

    reader = _CallbackLocalFileReader(read_from_registered_handle)
    registry = ResolverRegistry(
        [
            LocalFilesystemResolver(
                allowed_roots=[tmp_path],
                file_reader=reader,
            )
        ]
    )

    result = registry.resolve_local_store(target)

    assert len(reader.calls) == 1
    assert path.read_bytes() == replacement
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == recorded
    assert result.source_system == "store"
    assert result.uri == "store://store/artifact.bin"
    assert result.detail is None


def test_scoped_resolution_leaves_canonicalization_to_broker_and_denies_opaquely(
    tmp_path, monkeypatch
):
    store_root = tmp_path / "store"
    store_root.mkdir()
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "artifact.bin", _sha256(b"x"))

    def deny_registered_target(reader_target, budget, _stdout_consumer):
        assert type(reader_target) is RegisteredLocalRegularFileTarget
        assert reader_target.store_root == str(store_root)
        assert reader_target.locator == ("artifact.bin",)
        return _clean_local_read(LocalRegularFileReadOutcome.DENIED, budget)

    reader = _CallbackLocalFileReader(deny_registered_target)
    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        file_reader=reader,
    )

    monkeypatch.setattr(
        artifact_resolution.os.path,
        "realpath",
        lambda _path: (_ for _ in ()).throw(
            AssertionError("application canonicalized a broker-owned target")
        ),
    )

    result = resolver.resolve_within_root(target)

    assert len(reader.calls) == 1
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == "store://store/artifact.bin"
    assert result.detail == "Local store artifact is not authorized."
    assert result.content is None


def test_scoped_resolution_passes_the_snapshotted_raw_store_target_to_broker(tmp_path):
    store_root = tmp_path / "store"
    sibling_root = tmp_path / "sibling"
    store_root.mkdir()
    sibling_root.mkdir()
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "artifact.bin", _sha256(b"sibling"))

    def deny_snapshotted_target(reader_target, budget, _stdout_consumer):
        assert type(reader_target) is RegisteredLocalRegularFileTarget
        assert reader_target.store_root == str(store_root)
        assert reader_target.locator == ("artifact.bin",)
        return _clean_local_read(LocalRegularFileReadOutcome.DENIED, budget)

    reader = _CallbackLocalFileReader(deny_snapshotted_target)
    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        file_reader=reader,
    )
    moved_root = tmp_path / "moved-store"
    store_root.rename(moved_root)
    sibling_root.rename(store_root)

    result = resolver.resolve_within_root(target)

    assert len(reader.calls) == 1
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == "store://store/artifact.bin"
    assert result.detail == "Local store artifact is not authorized."
    assert result.observed_hash is None
    assert result.content is None


def test_local_resolver_resolves_matching_reference_directly(tmp_path):
    data = b"first wins"
    path = _write(tmp_path, "a.txt", data)

    result = LocalFilesystemResolver().resolve(_local_ref(path, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED


def test_resolved_artifact_to_json_dict_omits_raw_bytes(tmp_path):
    data = b"payload"
    path = _write(tmp_path, "a.txt", data)
    result = LocalFilesystemResolver().resolve(_local_ref(path, _sha256(data)))

    payload = result.to_json_dict()

    assert payload["status"] == "verified"
    assert payload["returned_bytes"] == len(data)
    assert payload["size_bytes"] == len(data)
    assert "content" not in payload


@pytest.mark.parametrize(
    "status",
    [ResolutionStatus.DRIFTED, ResolutionStatus.UNRESOLVED],
)
def test_resolved_artifact_discards_content_unless_verified(status):
    result = ResolvedArtifact(
        status=status,
        source_system="custom",
        uri="custom://artifact",
        expected_hash=_sha256(b"recorded"),
        observed_hash=_sha256(b"attacker-controlled"),
        content=b"attacker-controlled",
        size_bytes=len(b"attacker-controlled"),
        fetched_at=datetime.now(timezone.utc),
        detail="diagnostic",
    )

    assert result.content is None
    assert result.returned_bytes == 0
    assert result.observed_hash == _sha256(b"attacker-controlled")
    assert result.size_bytes == len(b"attacker-controlled")
    assert result.detail == "diagnostic"


def test_resolved_artifact_downgrades_false_verified_status():
    result = ResolvedArtifact(
        status=ResolutionStatus.VERIFIED,
        source_system="custom",
        uri="custom://artifact",
        expected_hash=_sha256(b"recorded"),
        observed_hash=_sha256(b"attacker-controlled"),
        content=b"attacker-controlled",
        size_bytes=len(b"attacker-controlled"),
        fetched_at=datetime.now(timezone.utc),
    )

    assert result.status is ResolutionStatus.DRIFTED
    assert result.is_verified is False
    assert result.content is None
    assert result.returned_bytes == 0


def test_resolved_artifact_defensively_sanitizes_content_above_the_global_cap():
    content = b"x" * (MAX_INLINE_ARTIFACT_BYTES + 1)
    result = ResolvedArtifact(
        status=ResolutionStatus.VERIFIED,
        source_system="secret-source",
        uri="secret://locator",
        expected_hash=_sha256(content),
        observed_hash=_sha256(content),
        content_type="secret/type",
        size_bytes=len(content),
        content=content,
        truncated=True,
        fetched_at=datetime(2000, 1, 1, tzinfo=timezone.utc),
        detail="secret detail",
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.expected_hash == "unavailable"
    assert result.observed_hash is None
    assert result.content_type is None
    assert result.size_bytes is None
    assert result.content is None
    assert result.truncated is False
    assert result.fetched_at != datetime(2000, 1, 1, tzinfo=timezone.utc)
    assert "secret" not in str(result.to_json_dict())


def test_resolved_artifact_sanitizes_non_bytes_without_calling_hostile_len():
    class HostileContent:
        def __len__(self):
            raise AssertionError("attacker-controlled __len__ was called")

    result = ResolvedArtifact(
        status=ResolutionStatus.VERIFIED,
        source_system="secret-source",
        uri="secret://locator",
        expected_hash=_sha256(b"secret"),
        observed_hash=_sha256(b"secret"),
        content=HostileContent(),  # type: ignore[arg-type]
        fetched_at=datetime.now(timezone.utc),
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == "artifact://[redacted]"
    assert result.content is None
