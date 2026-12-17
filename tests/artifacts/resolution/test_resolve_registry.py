from datetime import datetime, timedelta, timezone, tzinfo

import pytest

import lab_tracker.artifact_resolution as artifact_resolution
from lab_tracker.artifact_resolution import (
    DEFAULT_MAX_BYTES,
    ArtifactResolver,
    GitStoreResolutionTarget,
    HttpStoreResolutionTarget,
    LocalFilesystemResolver,
    LocalStoreResolutionTarget,
    RcloneStoreResolutionTarget,
    RecoveryPolicy,
    ResolutionStatus,
    ResolvedArtifact,
    ResolverRegistry,
    ScopedGitStoreResolver,
    ScopedHttpStoreResolver,
    ScopedLocalStoreResolver,
    ScopedRcloneStoreResolver,
    default_registry,
)
from lab_tracker.artifact_resolution_limits import (
    ArtifactContentBoundsError,
)
from lab_tracker.local_filesystem_operations import (
    BoundedLocalFilesystemOperations,
)
from lab_tracker.local_path_policy import LocalPathPolicy
from lab_tracker.local_resolution_budget import (
    LocalResolutionLimits,
)
from lab_tracker.models import ExternalArtifactReference, StoreKind
from tests.support.artifact_resolution import (
    _CallbackLocalFileReader,
    _direct_recovery_result,
    _git_store_target,
    _local_ref,
    _local_store_target,
    _rclone_store_target,
    _registered_http_target,
    _sha256,
    _StaticLocalRecoveryEnumerator,
    _store_proof,
    _write,
)


class _RecordingPreparedResolver(
    ArtifactResolver,
    ScopedLocalStoreResolver,
    ScopedHttpStoreResolver,
    ScopedRcloneStoreResolver,
    ScopedGitStoreResolver,
):
    def __init__(self) -> None:
        self.can_resolve_references: list[ExternalArtifactReference] = []
        self.calls: list[
            tuple[
                str,
                object,
                int,
                tuple[int, int] | None,
            ]
        ] = []

    def can_resolve(self, ref: ExternalArtifactReference) -> bool:
        self.can_resolve_references.append(ref)
        return True

    def resolve(
        self,
        ref: ExternalArtifactReference,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        byte_range: tuple[int, int] | None = None,
    ) -> ResolvedArtifact:
        self.calls.append(("ordinary", ref, max_bytes, byte_range))
        return self._result(ref)

    def resolve_within_root(
        self,
        target: LocalStoreResolutionTarget,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        byte_range: tuple[int, int] | None = None,
    ) -> ResolvedArtifact:
        self.calls.append(("local", target, max_bytes, byte_range))
        return self._result(target.logical_reference)

    def resolve_within_http_store(
        self,
        target: HttpStoreResolutionTarget,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        byte_range: tuple[int, int] | None = None,
    ) -> ResolvedArtifact:
        self.calls.append(("http", target, max_bytes, byte_range))
        return self._result(target.logical_reference)

    def resolve_within_rclone_store(
        self,
        target: RcloneStoreResolutionTarget,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        byte_range: tuple[int, int] | None = None,
    ) -> ResolvedArtifact:
        self.calls.append(("rclone", target, max_bytes, byte_range))
        return self._result(target.logical_reference)

    def resolve_within_git_store(
        self,
        target: GitStoreResolutionTarget,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        byte_range: tuple[int, int] | None = None,
    ) -> ResolvedArtifact:
        self.calls.append(("git", target, max_bytes, byte_range))
        return self._result(target.logical_reference)

    @staticmethod
    def _result(ref: ExternalArtifactReference) -> ResolvedArtifact:
        return ResolvedArtifact(
            status=ResolutionStatus.UNRESOLVED,
            source_system=ref.source_system,
            uri=ref.uri,
            expected_hash=ref.content_hash,
            fetched_at=datetime.now(timezone.utc),
            detail="recorded",
        )


def test_registry_returns_precomputed_prepared_result_without_resolver_work():
    resolver = _RecordingPreparedResolver()
    precomputed = ResolvedArtifact(
        status=ResolutionStatus.UNRESOLVED,
        source_system="store",
        uri="store://[redacted]",
        expected_hash=_sha256(b"artifact"),
        fetched_at=datetime.now(timezone.utc),
        detail="Store artifact could not be resolved.",
    )

    result = ResolverRegistry([resolver]).resolve_prepared(
        precomputed,
        max_bytes=17,
        byte_range=(2, 5),
    )

    assert result is not precomputed
    assert result == precomputed
    assert resolver.can_resolve_references == []
    assert resolver.calls == []


@pytest.mark.parametrize(
    "status",
    (ResolutionStatus.VERIFIED, ResolutionStatus.DRIFTED),
)
def test_registry_rejects_precomputed_integrity_results(status):
    content = b"secret precomputed bytes"
    precomputed = ResolvedArtifact(
        status=status,
        source_system="secret-source",
        uri="secret://locator",
        expected_hash=_sha256(content),
        observed_hash=_sha256(content),
        content=content,
        size_bytes=len(content),
        fetched_at=datetime.now(timezone.utc),
        detail="secret detail",
    )

    result = ResolverRegistry().resolve_prepared(precomputed)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.expected_hash == "unavailable"
    assert result.observed_hash is None
    assert result.content_type is None
    assert result.size_bytes is None
    assert result.content is None
    assert result.truncated is False
    assert "secret" not in str(result.to_json_dict())


def test_registry_rejects_a_mutated_content_bearing_precomputed_failure():
    precomputed = ResolvedArtifact(
        status=ResolutionStatus.UNRESOLVED,
        source_system="secret-source",
        uri="secret://locator",
        expected_hash=_sha256(b"secret"),
        fetched_at=datetime.now(timezone.utc),
        detail="secret detail",
    )
    object.__setattr__(precomputed, "content", b"secret")

    result = ResolverRegistry().resolve_prepared(precomputed)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.content is None
    assert "secret" not in str(result.to_json_dict())


def test_registry_rejects_a_precomputed_resolved_artifact_subclass():
    class CustomResolvedArtifact(ResolvedArtifact):
        pass

    target = CustomResolvedArtifact(
        status=ResolutionStatus.UNRESOLVED,
        source_system="secret-source",
        uri="secret://locator",
        expected_hash=_sha256(b"secret"),
        fetched_at=datetime.now(timezone.utc),
        detail="secret detail",
    )

    result = ResolverRegistry().resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert "secret" not in str(result.to_json_dict())


def test_registry_rejects_raw_external_reference_without_resolver_work():
    resolver = _RecordingPreparedResolver()
    reference = ExternalArtifactReference(
        source_system="test",
        uri="test://artifact",
        content_hash=_sha256(b"artifact"),
    )

    result = ResolverRegistry([resolver]).resolve_prepared(
        reference,
        max_bytes=17,
        byte_range=(2, 5),
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.expected_hash == "unavailable"
    assert result.observed_hash is None
    assert result.content is None
    assert result.detail == "Prepared artifact resolution target is unsupported."
    assert resolver.can_resolve_references == []
    assert resolver.calls == []


@pytest.mark.parametrize("with_configured_registry", (False, True))
def test_prepared_registry_selector_rejects_runtime_raw_reference_without_config(
    monkeypatch,
    with_configured_registry,
):
    reference = ExternalArtifactReference(
        source_system="file",
        uri="file:///operator/private/secret.bin",
        content_hash=_sha256(b"secret"),
    )
    configured = ResolverRegistry([_RecordingPreparedResolver()])

    def unexpected_registry_from_env():
        raise AssertionError("unprepared target loaded resolver configuration")

    monkeypatch.setattr(
        artifact_resolution,
        "registry_from_env",
        unexpected_registry_from_env,
    )

    selected = artifact_resolution.resolver_registry_for_prepared_target(
        reference,  # type: ignore[arg-type]
        configured=configured if with_configured_registry else None,
    )

    assert selected is not configured
    result = selected.resolve_prepared(reference)
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.content is None


def test_registry_dispatches_prepared_local_target_to_scoped_resolver(tmp_path):
    store_root = tmp_path / "store"
    store_root.mkdir()
    target = _local_store_target(
        _store_proof(StoreKind.LOCAL_FS, str(store_root)),
        "artifact.bin",
        _sha256(b"artifact"),
    )
    resolver = _RecordingPreparedResolver()

    result = ResolverRegistry([resolver]).resolve_prepared(
        target,
        max_bytes=17,
        byte_range=(2, 5),
    )

    assert result.uri == target.logical_reference.uri
    assert resolver.can_resolve_references == []
    assert resolver.calls == [("local", target, 17, (2, 5))]


def test_registry_dispatches_prepared_http_target_to_scoped_resolver():
    target = _registered_http_target()
    resolver = _RecordingPreparedResolver()

    result = ResolverRegistry([resolver]).resolve_prepared(
        target,
        max_bytes=17,
        byte_range=(2, 5),
    )

    assert result.uri == target.logical_reference.uri
    assert resolver.can_resolve_references == []
    assert resolver.calls == [("http", target, 17, (2, 5))]


def test_registry_dispatches_prepared_rclone_target_to_scoped_resolver():
    target = _rclone_store_target()
    resolver = _RecordingPreparedResolver()

    result = ResolverRegistry([resolver]).resolve_prepared(
        target,
        max_bytes=17,
        byte_range=(2, 5),
    )

    assert result.uri == target.logical_reference.uri
    assert resolver.can_resolve_references == []
    assert resolver.calls == [("rclone", target, 17, (2, 5))]


def test_registry_dispatches_prepared_git_target_to_scoped_resolver():
    target = _git_store_target()
    resolver = _RecordingPreparedResolver()

    result = ResolverRegistry([resolver]).resolve_prepared(
        target,
        max_bytes=17,
        byte_range=(2, 5),
    )

    assert result.uri == target.logical_reference.uri
    assert resolver.can_resolve_references == []
    assert resolver.calls == [("git", target, 17, (2, 5))]


def test_registry_does_not_fall_back_to_generic_rclone_for_registered_target():
    target = _rclone_store_target()

    class OrdinaryOnlyResolver(ArtifactResolver):
        def can_resolve(self, _ref):
            raise AssertionError("registered target reached generic dispatch")

        def resolve(self, _ref, *, max_bytes=DEFAULT_MAX_BYTES, byte_range=None):
            raise AssertionError("registered target reached generic dispatch")

    result = ResolverRegistry([OrdinaryOnlyResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == target.logical_reference.uri
    assert result.detail == "No scoped rclone-store resolver is registered."


def test_registry_does_not_fall_back_to_generic_git_for_registered_target():
    target = _git_store_target()

    class OrdinaryOnlyResolver(ArtifactResolver):
        def can_resolve(self, _ref):
            raise AssertionError("registered target reached generic dispatch")

        def resolve(self, _ref, *, max_bytes=DEFAULT_MAX_BYTES, byte_range=None):
            raise AssertionError("registered target reached generic dispatch")

    result = ResolverRegistry([OrdinaryOnlyResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == target.logical_reference.uri
    assert result.detail == "No scoped Git-store resolver is registered."


def test_registry_rejects_unsupported_prepared_runtime_type_without_reflection():
    class SensitiveTarget:
        def __str__(self) -> str:
            raise AssertionError("unsupported target was stringified")

        def __repr__(self) -> str:
            raise AssertionError("unsupported target was represented")

    resolver = _RecordingPreparedResolver()

    result = ResolverRegistry([resolver]).resolve_prepared(
        SensitiveTarget(),  # type: ignore[arg-type]
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.expected_hash == "unavailable"
    assert result.observed_hash is None
    assert result.content is None
    assert result.detail == "Prepared artifact resolution target is unsupported."
    assert resolver.can_resolve_references == []
    assert resolver.calls == []


@pytest.mark.parametrize("invalid_max_bytes", [True, None])
def test_registry_validates_view_before_dispatch_or_target_inspection(
    invalid_max_bytes,
):
    resolver = _RecordingPreparedResolver()
    registry = ResolverRegistry([resolver])
    reference = ExternalArtifactReference(
        source_system="test",
        uri="test://artifact",
        content_hash=_sha256(b"artifact"),
    )

    with pytest.raises(ArtifactContentBoundsError):
        registry.resolve(reference, max_bytes=invalid_max_bytes)
    for method_name in (
        "resolve_prepared",
        "resolve_local_store",
        "resolve_http_store",
        "resolve_rclone_store",
        "resolve_git_store",
    ):
        with pytest.raises(ArtifactContentBoundsError):
            getattr(registry, method_name)(
                object(),
                max_bytes=invalid_max_bytes,
            )

    assert resolver.can_resolve_references == []
    assert resolver.calls == []


def test_registry_rejects_an_exact_target_with_missing_identity_without_dispatch():
    resolver = _RecordingPreparedResolver()
    malformed = object.__new__(HttpStoreResolutionTarget)

    result = ResolverRegistry([resolver]).resolve_prepared(malformed)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert resolver.can_resolve_references == []
    assert resolver.calls == []


def test_hash_collector_rejects_missing_resolver_limit_before_consuming_chunks():
    with pytest.raises(ArtifactContentBoundsError, match="must be an integer"):
        artifact_resolution._HashCollector(  # type: ignore[attr-defined]
            algorithm="sha256",
            max_bytes=None,
            window=None,
        )


def test_every_scoped_registry_dispatch_path_rejects_custom_output_overruns(tmp_path):
    content = b"secret artifact content"
    local_root = tmp_path / "store"
    local_root.mkdir()
    targets = (
        _local_store_target(
            _store_proof(StoreKind.LOCAL_FS, str(local_root)),
            "artifact.bin",
            _sha256(content),
        ),
        _registered_http_target(content_hash=_sha256(content)),
        _rclone_store_target(content_hash=_sha256(content)),
        _git_store_target(content_hash=_sha256(content)),
    )

    class OverproducingResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(ref):
            return ResolvedArtifact(
                status=ResolutionStatus.VERIFIED,
                source_system="secret-source",
                uri="secret://adapter-locator",
                expected_hash=ref.content_hash,
                observed_hash=ref.content_hash,
                content_type="secret/type",
                size_bytes=len(content),
                content=content,
                truncated=True,
                fetched_at=datetime.now(timezone.utc),
                detail="secret detail",
            )

    resolver = OverproducingResolver()
    registry = ResolverRegistry([resolver])
    calls = (
        lambda: registry.resolve_local_store(targets[0], max_bytes=1),
        lambda: registry.resolve_http_store(targets[1], max_bytes=1),
        lambda: registry.resolve_rclone_store(targets[2], max_bytes=1),
        lambda: registry.resolve_git_store(targets[3], max_bytes=1),
    )

    for call in calls:
        result = call()
        assert result.status is ResolutionStatus.UNRESOLVED
        assert result.source_system == "artifact"
        assert result.uri == "artifact://[redacted]"
        assert result.expected_hash == "unavailable"
        assert result.observed_hash is None
        assert result.content_type is None
        assert result.size_bytes is None
        assert result.content is None
        assert result.truncated is False
        assert "secret" not in str(result.to_json_dict())


def test_registry_rejects_self_consistent_output_for_a_different_artifact():
    requested = b"requested"
    substituted = b"substituted secret"
    target = _registered_http_target(content_hash=_sha256(requested))

    class SubstitutingResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(_ref):
            substituted_hash = _sha256(substituted)
            return ResolvedArtifact(
                status=ResolutionStatus.VERIFIED,
                source_system="secret-source",
                uri="secret://different-artifact",
                expected_hash=substituted_hash,
                observed_hash=substituted_hash,
                size_bytes=len(substituted),
                content=substituted,
                fetched_at=datetime.now(timezone.utc),
            )

    result = ResolverRegistry([SubstitutingResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.content is None
    assert "secret" not in str(result.to_json_dict())


def test_registry_rehashes_a_complete_verified_result_before_accepting_content():
    requested = b"right"
    substituted = b"wrong"
    target = _registered_http_target(content_hash=_sha256(requested))

    class LyingResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(ref):
            return ResolvedArtifact(
                status=ResolutionStatus.VERIFIED,
                source_system=ref.source_system,
                uri=ref.uri,
                expected_hash=ref.content_hash,
                observed_hash=ref.content_hash,
                size_bytes=len(substituted),
                content=substituted,
                fetched_at=datetime.now(timezone.utc),
            )

    result = ResolverRegistry([LyingResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.content is None


def test_registry_snapshots_identity_before_a_resolver_can_mutate_its_reference():
    requested = b"requested"
    substituted = b"substituted secret"
    target = _registered_http_target(content_hash=_sha256(requested))

    class MutatingResolver(_RecordingPreparedResolver):
        def resolve_within_http_store(
            self,
            target,
            *,
            max_bytes=DEFAULT_MAX_BYTES,
            byte_range=None,
        ):
            ref = target.logical_reference
            object.__setattr__(ref, "source_system", "secret-source")
            object.__setattr__(ref, "uri", "secret://different-artifact")
            object.__setattr__(ref, "content_hash", _sha256(substituted))
            return ResolvedArtifact(
                status=ResolutionStatus.VERIFIED,
                source_system=ref.source_system,
                uri=ref.uri,
                expected_hash=ref.content_hash,
                observed_hash=ref.content_hash,
                size_bytes=len(substituted),
                content=substituted,
                fetched_at=datetime.now(timezone.utc),
            )

    result = ResolverRegistry([MutatingResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.content is None
    assert "secret" not in str(result.to_json_dict())


def test_registry_returns_a_detached_snapshot_of_an_accepted_result():
    content = b"ok"
    target = _registered_http_target(content_hash=_sha256(content))
    reference = target.logical_reference

    class RetainingResolver(_RecordingPreparedResolver):
        def __init__(self):
            super().__init__()
            self.returned = ResolvedArtifact(
                status=ResolutionStatus.VERIFIED,
                source_system=reference.source_system,
                uri=reference.uri,
                expected_hash=reference.content_hash,
                observed_hash=reference.content_hash,
                size_bytes=len(content),
                content=content,
                fetched_at=datetime.now(timezone.utc),
            )

        def _result(self, _ref):
            return self.returned

    resolver = RetainingResolver()
    result = ResolverRegistry([resolver]).resolve_prepared(target)

    assert result is not resolver.returned
    object.__setattr__(resolver.returned, "content", b"mutated secret")
    object.__setattr__(resolver.returned, "uri", "secret://mutated")
    assert result.status is ResolutionStatus.VERIFIED
    assert result.uri == reference.uri
    assert result.content == content


def test_registry_preserves_safe_unresolved_diagnostics_and_normalizes_timestamp():
    target = _registered_http_target(content_hash=_sha256(b"requested"))
    offset = timezone(timedelta(hours=2))

    class DiagnosticResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(ref):
            return ResolvedArtifact(
                status=ResolutionStatus.UNRESOLVED,
                source_system=ref.source_system,
                uri=ref.uri,
                expected_hash=ref.content_hash,
                observed_hash=_sha256(b"partial"),
                content_type="application/octet-stream",
                size_bytes=17,
                truncated=True,
                fetched_at=datetime.now(offset),
                detail="Safe diagnostic metadata.",
            )

    result = ResolverRegistry([DiagnosticResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.observed_hash == _sha256(b"partial")
    assert result.content_type == "application/octet-stream"
    assert result.size_bytes == 17
    assert result.truncated is True
    assert result.content is None
    assert result.fetched_at.tzinfo is timezone.utc


def test_registry_rejects_an_exact_result_with_missing_fields_without_raising():
    target = _registered_http_target(content_hash=_sha256(b"requested"))
    malformed = object.__new__(ResolvedArtifact)

    class MissingFieldsResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(_ref):
            return malformed

    result = ResolverRegistry([MissingFieldsResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"


def test_registry_rejects_a_semantically_naive_aware_datetime():
    class SemanticallyNaiveTimezone(tzinfo):
        def utcoffset(self, _dt):
            return None

        def dst(self, _dt):
            return None

    target = _registered_http_target(content_hash=_sha256(b"requested"))

    class NaiveTimestampResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(ref):
            return ResolvedArtifact(
                status=ResolutionStatus.UNRESOLVED,
                source_system=ref.source_system,
                uri=ref.uri,
                expected_hash=ref.content_hash,
                fetched_at=datetime(2026, 1, 1, tzinfo=SemanticallyNaiveTimezone()),
            )

    result = ResolverRegistry([NaiveTimestampResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("status", "unresolved"),
        ("source_system", object()),
        ("observed_hash", object()),
        ("content_type", object()),
        ("size_bytes", True),
        ("truncated", 0),
        ("fetched_at", datetime.now()),
        ("detail", object()),
    ),
)
def test_registry_rejects_malformed_exact_result_fields_without_serializing_them(
    field,
    value,
):
    target = _registered_http_target(content_hash=_sha256(b"requested"))
    reference = target.logical_reference
    malformed = ResolvedArtifact(
        status=ResolutionStatus.UNRESOLVED,
        source_system=reference.source_system,
        uri=reference.uri,
        expected_hash=reference.content_hash,
        fetched_at=datetime.now(timezone.utc),
        detail="diagnostic",
    )
    object.__setattr__(malformed, field, value)

    class MalformedResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(_ref):
            return malformed

    result = ResolverRegistry([MalformedResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.to_json_dict()["status"] == "unresolved"


@pytest.mark.parametrize(
    ("size_bytes", "truncated"),
    (
        (1, False),
        (2, True),
        (3, False),
    ),
)
def test_registry_rejects_inconsistent_verified_size_and_truncation(
    size_bytes,
    truncated,
):
    content = b"ok"
    target = _registered_http_target(content_hash=_sha256(content))

    class InconsistentResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(ref):
            return ResolvedArtifact(
                status=ResolutionStatus.VERIFIED,
                source_system=ref.source_system,
                uri=ref.uri,
                expected_hash=ref.content_hash,
                observed_hash=ref.content_hash,
                size_bytes=size_bytes,
                content=content,
                truncated=truncated,
                fetched_at=datetime.now(timezone.utc),
            )

    resolver = InconsistentResolver()
    result = ResolverRegistry([resolver]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.content is None
    assert len(resolver.calls) == 1


def test_registry_rejects_a_resolver_result_subclass():
    content = b"content"
    target = _registered_http_target(content_hash=_sha256(content))

    class CustomResolvedArtifact(ResolvedArtifact):
        pass

    class CustomResolver(_RecordingPreparedResolver):
        @staticmethod
        def _result(ref):
            return CustomResolvedArtifact(
                status=ResolutionStatus.UNRESOLVED,
                source_system=ref.source_system,
                uri=ref.uri,
                expected_hash=ref.content_hash,
                fetched_at=datetime.now(timezone.utc),
            )

    result = ResolverRegistry([CustomResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"


def test_default_registry_configures_working_local_resolver(tmp_path):
    data = b"hello"
    path = _write(tmp_path, "a.txt", data)
    registry = default_registry()
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )

    result = resolver.resolve(_local_ref(path, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED


def test_registry_resolve_denies_direct_reference_without_adapter_dispatch():
    resolver = _RecordingPreparedResolver()
    registry = ResolverRegistry([resolver])
    ref = ExternalArtifactReference(
        source_system="s3", uri="s3://bucket/key", content_hash=_sha256(b"x")
    )

    result = registry.resolve(ref)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.source_system == "artifact"
    assert result.uri == "artifact://[redacted]"
    assert result.expected_hash == "unavailable"
    assert result.detail == "Direct artifact references are metadata only."
    assert resolver.can_resolve_references == []
    assert resolver.calls == []


def test_default_registry_threads_allowed_roots_into_local_resolver(tmp_path):
    allowed = tmp_path / "store"
    allowed.mkdir()
    outside = _write(tmp_path, "secret.txt", b"nope")
    registry = default_registry(allowed_roots=[allowed])
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )

    result = resolver.resolve(_local_ref(outside, _sha256(b"nope")))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_default_registry_preserves_explicit_local_policy_identity(tmp_path):
    data = b"shared local policy"
    inside = _write(tmp_path, "shared.txt", data)
    policy = LocalPathPolicy([tmp_path])

    registry = default_registry(
        allowed_roots=[],
        local_path_policy=policy,
    )
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )
    result = resolver.resolve(_local_ref(inside, _sha256(data)))

    assert isinstance(resolver._file_reader, BoundedLocalFilesystemOperations)
    assert resolver._recovery_enumerator is resolver._file_reader
    assert resolver._file_reader.authority.legacy_roots == (str(tmp_path),)
    assert not hasattr(resolver, "_operator_policy")
    assert result.status is ResolutionStatus.VERIFIED


def test_default_registry_preserves_explicit_local_reader_limits_and_recovery_identity():
    def unexpected_read(_target, _budget, _stdout_consumer):
        raise AssertionError("identity test unexpectedly read a file")

    reader = _CallbackLocalFileReader(unexpected_read)
    enumerator = _StaticLocalRecoveryEnumerator(_direct_recovery_result())
    limits = LocalResolutionLimits(max_read_bytes=1234, deadline_seconds=2.5)
    recovery = RecoveryPolicy(
        enabled=True,
        max_files=7,
        max_directories=11,
        max_bytes=1234,
    )

    registry = default_registry(
        local_file_reader=reader,
        local_recovery_enumerator=enumerator,
        local_resolution_limits=limits,
        recovery=recovery,
    )
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )

    assert resolver._file_reader is reader
    assert resolver._recovery_enumerator is enumerator
    assert resolver._limits is limits
    assert resolver._recovery is recovery


def test_registry_never_falls_back_to_ordinary_resolve_for_local_store(tmp_path):
    store_root = tmp_path / "store"
    store_root.mkdir()
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "artifact.bin", _sha256(b"x"))

    class OrdinaryOnlyResolver(ArtifactResolver):
        def can_resolve(self, ref):
            return True

        def resolve(self, ref, *, max_bytes=DEFAULT_MAX_BYTES, byte_range=None):
            raise AssertionError("scoped dispatch fell back to ordinary resolution")

    result = ResolverRegistry([OrdinaryOnlyResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == target.logical_reference.uri
    assert result.detail == "No scoped local-store resolver is registered."


def test_registry_never_falls_back_to_ordinary_resolve_for_http_store():
    target = _registered_http_target()

    class OrdinaryOnlyResolver(ArtifactResolver):
        def can_resolve(self, ref):
            return True

        def resolve(self, ref, *, max_bytes=DEFAULT_MAX_BYTES, byte_range=None):
            raise AssertionError("scoped dispatch fell back to ordinary resolution")

    result = ResolverRegistry([OrdinaryOnlyResolver()]).resolve_prepared(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == target.logical_reference.uri
    assert result.detail == "No scoped HTTP-store resolver is registered."
