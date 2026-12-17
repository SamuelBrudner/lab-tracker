import pytest

from lab_tracker.artifact_resolution import (
    GitResolver,
    HttpResolver,
    LocalFilesystemResolver,
    RcloneResolver,
    ResolutionStatus,
    outbound_http_policy_from_env,
    registry_from_env,
)
from lab_tracker.git_remote_policy import (
    GitRemotePolicy,
)
from lab_tracker.local_filesystem_operations import (
    BoundedLocalFilesystemOperations,
)
from lab_tracker.local_path_policy import LocalPathPolicy
from lab_tracker.local_resolution_budget import (
    LocalResolutionLimits,
)
from lab_tracker.outbound_http import (
    ApprovedSocketAddress,
    OutboundHttpPolicy,
)
from lab_tracker.rclone_remote_policy import RcloneRemotePolicy
from tests.support.artifact_resolution import (
    _CallbackLocalFileReader,
    _direct_recovery_result,
    _FalseyLocalPathPolicy,
    _local_ref,
    _sha256,
    _StaticLocalRecoveryEnumerator,
    _write,
)
from tests.support.http import (
    FakeAddressResolver,
    FakeSafeHttpClient,
)


def test_registry_from_env_rejects_conflicting_injected_local_byte_limits(
    monkeypatch,
):
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_RECOVERY_MAX_BYTES", "8")

    with pytest.raises(
        ValueError,
        match=r"^Local recovery and resolution byte limits must match\.$",
    ):
        registry_from_env(
            local_resolution_limits=LocalResolutionLimits(max_read_bytes=9),
        )


def test_registry_from_env_explicit_local_policy_overrides_environment_without_parsing(
    tmp_path,
    monkeypatch,
):
    data = b"settings-selected local authority"
    inside = _write(tmp_path, "selected.txt", data)
    policy = _FalseyLocalPathPolicy([tmp_path])
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_ALLOWED_ROOTS",
        "//environment.example/secret-untrusted-root",
    )

    def unexpected_environment_parse(_cls, _raw):
        raise AssertionError("explicit local policy still parsed the environment")

    monkeypatch.setattr(
        LocalPathPolicy,
        "from_config",
        classmethod(unexpected_environment_parse),
    )

    registry = registry_from_env(
        local_path_policy=policy,
        http_policy=OutboundHttpPolicy(),
        rclone_remote_policy=RcloneRemotePolicy.deny_all(),
        git_remote_policy=GitRemotePolicy.deny_all(),
    )
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )
    result = resolver.resolve(_local_ref(inside, _sha256(data)))

    assert not policy
    assert isinstance(resolver._file_reader, BoundedLocalFilesystemOperations)
    assert resolver._recovery_enumerator is resolver._file_reader
    assert resolver._file_reader.authority.legacy_roots == (str(tmp_path),)
    assert not hasattr(resolver, "_operator_policy")
    assert result.status is ResolutionStatus.VERIFIED


def test_registry_from_env_shared_local_roles_do_not_construct_transitional_policy(
    monkeypatch,
):
    def unexpected_environment_parse(_cls, _raw):
        raise AssertionError("shared local roles still parsed a path policy")

    def unexpected_read(_target, _budget, _stdout_consumer):
        raise AssertionError("composition test unexpectedly read a file")

    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_ALLOWED_ROOTS",
        "//environment.example/untrusted-root",
    )
    monkeypatch.setattr(
        LocalPathPolicy,
        "from_config",
        classmethod(unexpected_environment_parse),
    )
    reader = _CallbackLocalFileReader(unexpected_read)
    enumerator = _StaticLocalRecoveryEnumerator(_direct_recovery_result())

    registry = registry_from_env(
        local_file_reader=reader,
        local_recovery_enumerator=enumerator,
        http_policy=OutboundHttpPolicy(),
        rclone_remote_policy=RcloneRemotePolicy.deny_all(),
        git_remote_policy=GitRemotePolicy.deny_all(),
    )
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )

    assert resolver._file_reader is reader
    assert resolver._recovery_enumerator is enumerator
    assert not hasattr(resolver, "_operator_policy")


def test_registry_from_env_honors_http_deadline_without_runtime_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_DEADLINE_SECONDS",
        "2.5",
    )

    http_client = FakeSafeHttpClient(())
    registry = registry_from_env(
        http_policy=OutboundHttpPolicy(
            address_resolver=FakeAddressResolver(),
        ),
        http_client=http_client,
    )

    http_resolver = next(
        resolver for resolver in registry._resolvers if isinstance(resolver, HttpResolver)
    )
    assert http_resolver._deadline_seconds == 2.5
    assert http_resolver._client is http_client


@pytest.mark.parametrize("value", ("0", "-1", "nan", "inf", "not-a-number"))
def test_registry_from_env_rejects_invalid_http_deadline(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_DEADLINE_SECONDS",
        value,
    )

    with pytest.raises(
        ValueError,
        match="LAB_TRACKER_RESOLVER_HTTP_DEADLINE_SECONDS",
    ):
        registry_from_env()


def test_registry_from_env_rejects_http_deadline_above_one_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_DEADLINE_SECONDS",
        "86400.0001",
    )

    with pytest.raises(
        ValueError,
        match="LAB_TRACKER_RESOLVER_HTTP_DEADLINE_SECONDS",
    ):
        registry_from_env()


def test_registry_from_env_honors_subprocess_deadline_without_runtime_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_SUBPROCESS_DEADLINE_SECONDS",
        "2.5",
    )

    registry = registry_from_env()

    process_resolvers = [
        resolver
        for resolver in registry._resolvers
        if isinstance(resolver, (RcloneResolver, GitResolver))
    ]
    assert len(process_resolvers) == 2
    assert all(resolver._deadline_seconds == 2.5 for resolver in process_resolvers)


@pytest.mark.parametrize("value", ("0", "-1", "nan", "inf", "not-a-number"))
def test_registry_from_env_rejects_invalid_subprocess_deadline(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_SUBPROCESS_DEADLINE_SECONDS",
        value,
    )

    with pytest.raises(
        ValueError,
        match="LAB_TRACKER_RESOLVER_SUBPROCESS_DEADLINE_SECONDS",
    ):
        registry_from_env()


def test_registry_from_env_rejects_subprocess_deadline_above_one_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_SUBPROCESS_DEADLINE_SECONDS",
        "86400.0001",
    )

    with pytest.raises(
        ValueError,
        match="LAB_TRACKER_RESOLVER_SUBPROCESS_DEADLINE_SECONDS",
    ):
        registry_from_env()


def test_outbound_http_policy_from_env_requires_complete_internal_override(
    monkeypatch,
):
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_ALLOWED_AUTHORITIES",
        "http://10.20.1.7",
    )
    monkeypatch.delenv(
        "LAB_TRACKER_RESOLVER_HTTP_ALLOWED_NETWORKS",
        raising=False,
    )

    with pytest.raises(ValueError, match="both exact authorities and networks"):
        outbound_http_policy_from_env()


def test_outbound_http_policy_from_env_allows_exact_internal_literal(
    monkeypatch,
):
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_ALLOWED_AUTHORITIES",
        "http://10.20.1.7",
    )
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_ALLOWED_NETWORKS",
        "10.20.0.0/16",
    )

    target = outbound_http_policy_from_env().authorize("http://10.20.1.7/artifact.bin")

    assert target.addresses == (ApprovedSocketAddress.from_ip("10.20.1.7", 80),)


def test_outbound_http_policy_from_env_rejects_empty_list_entries(
    monkeypatch,
):
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_ALLOWED_AUTHORITIES",
        "http://10.20.1.7,",
    )
    monkeypatch.setenv(
        "LAB_TRACKER_RESOLVER_HTTP_ALLOWED_NETWORKS",
        "10.20.0.0/16",
    )

    with pytest.raises(ValueError, match="contains an empty entry"):
        outbound_http_policy_from_env()
