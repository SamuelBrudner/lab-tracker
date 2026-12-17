import pytest

from lab_tracker.artifact_resolution import (
    GitResolver,
    LocalFilesystemResolver,
    RcloneCompleted,
    RcloneResolver,
    ResolutionStatus,
    default_registry,
    registry_from_env,
)
from lab_tracker.local_filesystem_operations import (
    BoundedLocalFilesystemOperations,
)
from lab_tracker.models import ExternalArtifactReference
from lab_tracker.outbound_http import (
    OutboundHttpPolicy,
)
from lab_tracker.rclone_remote_policy import RcloneRemotePolicy
from tests.support.artifact_resolution import (
    _fake_rclone_runner,
    _FakeProcessExecutor,
    _rclone_policy,
    _rclone_store_target,
    _sha256,
)
from tests.support.http import (
    FakeClock,
)


def _rclone_ref(uri: str, content_hash: str) -> ExternalArtifactReference:
    return ExternalArtifactReference(source_system="rclone", uri=uri, content_hash=content_hash)


def test_rclone_resolver_verifies_object():
    data = b"object stored in onedrive via rclone"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("lab-onedrive"),
    )

    result = resolver.resolve(
        _rclone_ref("rclone://lab-onedrive/experiments/001/x.bin", _sha256(data))
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.size_bytes == len(data)
    # rclone target maps rclone://remote/path -> remote:path
    assert runner.calls[0] == ["size", "--json", "lab-onedrive:experiments/001/x.bin"]
    assert runner.calls[1] == ["cat", "lab-onedrive:experiments/001/x.bin"]


def test_rclone_resolver_uses_registered_target_without_generic_uri_reparse(
    monkeypatch,
):
    data = b"registered rclone object"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("Lab Team@org"),
    )
    target = _rclone_store_target(
        root="/experiments",
        remote="Lab Team@org",
        locator_path="--results/x.bin",
        content_hash=_sha256(data),
    )

    def unexpected_generic_parse(_uri):
        raise AssertionError("registered target reached generic rclone URI parsing")

    monkeypatch.setattr(resolver, "_rclone_target", unexpected_generic_parse)

    result = resolver.resolve_within_rclone_store(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.uri == "store://lab/--results/x.bin"
    assert result.content == data
    assert runner.calls == [
        ["size", "--json", "Lab Team@org:/experiments/--results/x.bin"],
        ["cat", "Lab Team@org:/experiments/--results/x.bin"],
    ]


def test_rclone_registered_target_denied_by_exact_policy_before_process():
    runner = _fake_rclone_runner(size_bytes=1, body=b"x")
    target = _rclone_store_target(remote="lab+archive")

    result = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("LAB+archive"),
    ).resolve_within_rclone_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Remote is not in the rclone resolver allowlist."
    assert result.uri == "store://lab/001/x.fcs"
    assert runner.calls == []


def test_rclone_registered_target_invalid_hash_does_no_process_work():
    runner = _fake_rclone_runner(size_bytes=1, body=b"x")
    target = _rclone_store_target(content_hash="datalad-key:opaque")

    result = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("lab-onedrive"),
    ).resolve_within_rclone_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Cannot verify content hash with algorithm 'datalad-key'."
    assert runner.calls == []


def test_rclone_resolver_reports_drift():
    data = b"actual remote bytes"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
    )

    result = resolver.resolve(_rclone_ref("rclone://remote/x", _sha256(b"recorded")))

    assert result.status is ResolutionStatus.DRIFTED
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)
    assert result.content is None
    assert result.returned_bytes == 0


def test_rclone_resolver_missing_object_is_unresolved():
    runner = _fake_rclone_runner(size_bytes=None, body=b"")
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
    )

    result = resolver.resolve(_rclone_ref("rclone://remote/missing", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    # cat must not run when the object cannot be stat-ed.
    assert all(call[0] != "cat" for call in runner.calls)


def test_rclone_resolver_refuses_oversized_object():
    runner = _fake_rclone_runner(size_bytes=1_000_000, body=b"x")
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
        max_fetch_bytes=1024,
    )

    result = resolver.resolve(_rclone_ref("rclone://remote/big", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "limit" in (result.detail or "").lower()
    assert all(call[0] != "cat" for call in runner.calls)


def test_rclone_resolver_truncates_payload_but_verifies():
    data = b"abcdefghij"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
    )

    result = resolver.resolve(
        _rclone_ref("rclone://remote/x", _sha256(data)),
        max_bytes=4,
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"abcd"
    assert result.truncated is True


def test_rclone_resolver_caps_a_requested_byte_range_but_verifies():
    data = b"0123456789"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
    )

    result = resolver.resolve(
        _rclone_ref("rclone://remote/x", _sha256(data)),
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)


def test_scoped_rclone_resolver_caps_a_requested_byte_range_but_verifies():
    data = b"0123456789"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("lab-onedrive"),
    )
    target = _rclone_store_target(content_hash=_sha256(data))

    result = resolver.resolve_within_rclone_store(
        target,
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)
    assert result.uri == target.logical_reference.uri


def test_rclone_resolver_cat_failure_is_unresolved():
    data = b"data"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data, cat_returncode=1)
    resolver = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
    )

    result = resolver.resolve(_rclone_ref("rclone://remote/x", _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "rclone artifact resolution failed."


def test_rclone_resolver_missing_binary_is_unresolved():
    def runner(args):
        raise FileNotFoundError("rclone not installed")

    result = RcloneResolver(
        runner=runner,
        remote_policy=_rclone_policy("remote"),
    ).resolve(_rclone_ref("rclone://remote/x", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "rclone artifact resolution failed."


def test_rclone_executor_streams_under_one_deadline_and_verifies():
    data = b"streamed object"
    executor = _FakeProcessExecutor(
        [
            (0, (f'{{"bytes":{len(data)}}}'.encode(),), b""),
            (0, (b"streamed ", b"object"), b""),
        ]
    )
    resolver = RcloneResolver(
        executor=executor,
        remote_policy=_rclone_policy("lab"),
        max_fetch_bytes=len(data),
    )

    result = resolver.resolve(_rclone_ref("rclone://lab/private/x.bin", _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert [call["command"][1] for call in executor.calls] == ["size", "cat"]
    assert executor.calls[1]["streaming"] is True
    assert executor.calls[1]["stdout_limit_bytes"] == len(data)
    assert len({id(call["deadline"]) for call in executor.calls}) == 1


def test_rclone_actual_stream_growth_over_cap_discards_partial_result():
    executor = _FakeProcessExecutor(
        [
            (0, (b'{"bytes":2}',), b""),
            (0, (b"ab", b"secret-growth"), b""),
        ]
    )
    result = RcloneResolver(
        executor=executor,
        remote_policy=_rclone_policy("private"),
        max_fetch_bytes=2,
    ).resolve(_rclone_ref("rclone://private/secret.bin", _sha256(b"ab")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert result.observed_hash is None
    assert result.size_bytes is None
    assert result.detail == "rclone artifact resolution failed."
    assert result.to_json_dict()["uri"] == "rclone://[redacted]"


@pytest.mark.parametrize(
    "metadata",
    [
        b'{"bytes":true}',
        b"[]",
        b"null",
        b"true",
        b'"text"',
        b"[" * 30_000 + b"0" + b"]" * 30_000,
    ],
    ids=("boolean-size", "array", "null", "boolean", "string", "deeply-nested"),
)
def test_rclone_non_integer_or_non_object_size_metadata_is_rejected(metadata):
    executor = _FakeProcessExecutor([(0, (metadata,), b"")])

    result = RcloneResolver(
        executor=executor,
        remote_policy=_rclone_policy("private"),
    ).resolve(_rclone_ref("rclone://private/x", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "rclone artifact resolution failed."
    assert len(executor.calls) == 1


def test_rclone_rejects_decoded_control_character_before_spawn():
    executor = _FakeProcessExecutor([])

    result = RcloneResolver(
        executor=executor,
        remote_policy=_rclone_policy("private"),
    ).resolve(_rclone_ref("rclone://private/path%00secret", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Reference URI is not an rclone locator."
    assert result.to_json_dict()["uri"] == "rclone://[redacted]"
    assert executor.calls == []


def test_rclone_process_failure_redacts_target_credentials_and_stderr():
    secret = "remote-token-and-target"
    executor = _FakeProcessExecutor([OSError(secret)])
    result = RcloneResolver(
        executor=executor,
        remote_policy=_rclone_policy("private"),
    ).resolve(_rclone_ref(f"rclone://private/{secret}.bin", _sha256(b"x")))

    serialized = str(result.to_json_dict())
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "rclone artifact resolution failed."
    assert secret not in serialized


def test_rclone_deadline_is_not_reset_between_stat_and_cat():
    clock = FakeClock()

    def consume_budget(index, _deadline):
        clock.advance(0.75 if index == 0 else 0.5)

    executor = _FakeProcessExecutor(
        [
            (0, (b'{"bytes":1}',), b""),
            (0, (b"x",), b""),
        ],
        on_run=consume_budget,
    )
    result = RcloneResolver(
        executor=executor,
        remote_policy=_rclone_policy("private"),
        deadline_seconds=1.0,
        clock=clock,
    ).resolve(_rclone_ref("rclone://private/x", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "rclone artifact resolution failed."
    assert len(executor.calls) == 2
    assert executor.calls[0]["deadline"] is executor.calls[1]["deadline"]


def test_rclone_rejects_ambiguous_process_seams():
    with pytest.raises(ValueError, match="either runner or executor"):
        RcloneResolver(
            runner=_fake_rclone_runner(size_bytes=1, body=b"x"),
            executor=_FakeProcessExecutor([]),
            remote_policy=RcloneRemotePolicy.deny_all(),
        )


def test_rclone_resolver_can_resolve_only_rclone_scheme():
    resolver = RcloneResolver(
        runner=lambda args: RcloneCompleted(0, b"", b""),
        remote_policy=_rclone_policy("remote"),
    )
    assert resolver.can_resolve(_rclone_ref("rclone://remote/x", _sha256(b"x"))) is True
    assert (
        resolver.can_resolve(
            ExternalArtifactReference(
                source_system="s3", uri="s3://b/k", content_hash=_sha256(b"x")
            )
        )
        is False
    )


def test_rclone_resolver_denies_by_default_without_process_work():
    runner = _fake_rclone_runner(size_bytes=4, body=b"data")
    resolver = RcloneResolver(runner=runner)

    result = resolver.resolve(_rclone_ref("rclone://lab-onedrive/exp/x.bin", _sha256(b"data")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (result.detail or "")
    assert runner.calls == []


def test_rclone_resolver_refuses_remote_not_in_typed_policy():
    runner = _fake_rclone_runner(size_bytes=4, body=b"data")
    policy = _rclone_policy("lab-onedrive")
    resolver = RcloneResolver(runner=runner, remote_policy=policy)

    result = resolver.resolve(_rclone_ref("rclone://other-remote/exp/x.bin", _sha256(b"data")))

    assert resolver._remote_policy is policy
    assert result.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (result.detail or "")
    assert runner.calls == []


def test_rclone_resolver_preserves_typed_policy_identity_and_allows_exact_remote():
    data = b"allowed remote payload"
    runner = _fake_rclone_runner(size_bytes=len(data), body=data)
    policy = _rclone_policy("lab-onedrive")
    resolver = RcloneResolver(runner=runner, remote_policy=policy)

    result = resolver.resolve(_rclone_ref("rclone://lab-onedrive/exp/x.bin", _sha256(data)))

    assert resolver._remote_policy is policy
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_default_registry_preserves_explicit_rclone_policy_identity():
    policy = _rclone_policy("lab-onedrive")

    registry = default_registry(rclone_remote_policy=policy)

    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, RcloneResolver)
    )
    assert resolver._remote_policy is policy


def test_default_registry_preserves_even_a_falsey_rclone_policy_identity():
    class FalseyRclonePolicy(RcloneRemotePolicy):
        def __bool__(self):
            return False

    policy = FalseyRclonePolicy.from_config("lab-onedrive")

    registry = default_registry(rclone_remote_policy=policy)

    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, RcloneResolver)
    )
    assert resolver._remote_policy is policy


def test_default_registry_shares_even_a_falsey_process_executor():
    class FalseyExecutor:
        def __bool__(self):
            return False

    executor = FalseyExecutor()
    registry = default_registry(process_executor=executor)  # type: ignore[arg-type]
    rclone = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, RcloneResolver)
    )
    git = next(candidate for candidate in registry._resolvers if isinstance(candidate, GitResolver))
    local = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )

    assert rclone._executor is executor
    assert git._executor is executor
    assert isinstance(local._file_reader, BoundedLocalFilesystemOperations)
    assert local._file_reader.executor is executor


def test_registry_from_env_rclone_denies_remotes_by_default(monkeypatch):
    monkeypatch.delenv("LAB_TRACKER_RCLONE_ALLOWED_REMOTES", raising=False)

    registry = registry_from_env()
    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, RcloneResolver)
    )
    result = resolver.resolve(_rclone_ref("rclone://any-remote/x.bin", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (result.detail or "")


def test_registry_from_env_explicit_rclone_policy_overrides_environment(monkeypatch):
    policy = _rclone_policy("lab-onedrive")
    monkeypatch.setenv(
        "LAB_TRACKER_RCLONE_ALLOWED_REMOTES",
        "this/environment/value/is/intentionally/invalid",
    )

    registry = registry_from_env(
        rclone_remote_policy=policy,
        http_policy=OutboundHttpPolicy(),
    )

    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, RcloneResolver)
    )
    assert resolver._remote_policy is policy


def test_registry_from_env_rclone_allowlist_admits_named_remote(monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_RCLONE_ALLOWED_REMOTES", "lab-onedrive,backup")

    registry = registry_from_env()
    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, RcloneResolver)
    )
    denied = resolver.resolve(_rclone_ref("rclone://other/x.bin", _sha256(b"x")))

    assert denied.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (denied.detail or "")
    # A listed remote passes the allowlist gate (and then fails on the real
    # rclone binary being absent/unreachable in this environment, which is a
    # different detail message).
    allowed = resolver.resolve(_rclone_ref("rclone://lab-onedrive/x.bin", _sha256(b"x")))
    assert "allowlist" not in (allowed.detail or "")
