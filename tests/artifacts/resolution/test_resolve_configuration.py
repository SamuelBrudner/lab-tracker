import pytest

from lab_tracker.artifact_resolution import (
    GitCacheSettings,
    RecoveryPolicy,
    ResolutionStatus,
    default_registry,
    outbound_http_policy_from_env,
    registry_from_env,
)
from lab_tracker.bounded_subprocess import BoundedSubprocessExecutor, ProcessDeadline
from lab_tracker.local_filesystem_ports import LocalRegularFileReadOutcome
from lab_tracker.local_path_policy import LocalPathPolicy
from lab_tracker.local_resolution_budget import (
    LocalResolutionLimits,
)
from lab_tracker.models import StoreKind
from lab_tracker.outbound_http import (
    ApprovedSocketAddress,
    OutboundHttpDeadline,
    OutboundHttpPolicy,
)
from tests.artifacts.resolution.helpers import (
    _GIT_REMOTE,
    _PUBLIC_HTTP_IP,
    _CallbackLocalFileReader,
    _clean_local_read,
    _complete_local_read,
    _FakeProcessExecutor,
    _FalseyLocalPathPolicy,
    _forbid_real_processes,
    _git_policy,
    _git_store_target,
    _local_store_target,
    _rclone_policy,
    _rclone_store_target,
    _registered_http_target,
    _registered_recovery_result,
    _sha256,
    _StaticLocalRecoveryEnumerator,
    _store_proof,
    _write,
)
from tests.support.http import (
    FakeAddressResolver,
    FakeClock,
    FakeHttpResponse,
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


@pytest.fixture
def forbid_local_policy_parse(monkeypatch):
    def unexpected_environment_parse(_cls, _raw):
        raise AssertionError("explicit local settings still parsed a path policy")

    monkeypatch.setattr(LocalPathPolicy, "from_config", classmethod(unexpected_environment_parse))


@pytest.mark.parametrize("policy_type", [LocalPathPolicy, _FalseyLocalPathPolicy])
def test_registry_from_env_only_reads_and_recovers_in_explicit_root(
    tmp_path, monkeypatch, policy_type, forbid_local_policy_parse
):
    selected = tmp_path / "selected"
    sibling = tmp_path / "sibling"
    selected.mkdir()
    sibling.mkdir()
    data = b"settings-selected local authority"
    inside = _write(selected, "selected.txt", data)
    outside = _write(sibling, "other.txt", b"sibling")
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_ALLOWED_ROOTS", str(sibling))
    registry = registry_from_env(
        local_path_policy=policy_type([selected]),
        recovery=RecoveryPolicy(enabled=True),
    )
    target = _local_store_target(
        _store_proof(StoreKind.LOCAL_FS, str(selected)), inside.name, _sha256(data)
    )
    refused = registry.resolve_local_store(
        _local_store_target(
            _store_proof(StoreKind.LOCAL_FS, str(sibling)), outside.name, _sha256(b"sibling")
        )
    )
    assert refused.status is ResolutionStatus.UNRESOLVED
    assert refused.content is None

    direct = registry.resolve_local_store(target)
    assert direct.status is ResolutionStatus.VERIFIED
    assert direct.content == data
    inside.rename(selected / "moved.txt")
    recovered = registry.resolve_local_store(target)
    assert recovered.status is ResolutionStatus.VERIFIED
    assert recovered.content == data


def test_registry_from_env_uses_supplied_reader_and_recovery_enumerator(
    tmp_path, forbid_local_policy_parse
):
    data = b"from injected reader"

    def read(target, budget, stdout_consumer):
        if target.locator == ("missing.txt",):
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert target.locator == ("moved.txt",)
        return _complete_local_read(data, budget, stdout_consumer)

    reader = _CallbackLocalFileReader(read)
    enumerator = _StaticLocalRecoveryEnumerator(
        _registered_recovery_result(str(tmp_path), ("moved.txt",))
    )
    registry = registry_from_env(
        local_file_reader=reader,
        local_recovery_enumerator=enumerator,
        recovery=RecoveryPolicy(enabled=True),
    )
    target = _local_store_target(
        _store_proof(StoreKind.LOCAL_FS, str(tmp_path)), "missing.txt", _sha256(data)
    )
    result = registry.resolve_local_store(target)
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert [call.locator for call in reader.calls] == [("missing.txt",), ("moved.txt",)]
    assert [call["scope"].store_root for call in enumerator.calls] == [str(tmp_path)]


def test_default_registry_reads_local_file_through_falsey_process_executor(tmp_path):
    class FalseyExecutor(BoundedSubprocessExecutor):
        calls = 0

        def __bool__(self):
            return False

        def run(self, *args, **kwargs):
            self.calls += 1
            return super().run(*args, **kwargs)

    executor = FalseyExecutor()
    registry = default_registry(allowed_roots=[tmp_path], process_executor=executor)
    path = _write(tmp_path, "artifact.txt", b"local data")
    target = _local_store_target(
        _store_proof(StoreKind.LOCAL_FS, str(tmp_path)), path.name, _sha256(b"local data")
    )
    result = registry.resolve_local_store(target)
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"local data"
    assert executor.calls > 0


def _control_deadline_clock(monkeypatch, deadline_type):
    # Keep real budget checks while replacing only the source of elapsed time.
    fake_clock = FakeClock()
    after = deadline_type.after
    monkeypatch.setattr(
        deadline_type,
        "after",
        staticmethod(lambda seconds, **kwargs: after(seconds, clock=fake_clock)),
    )
    return fake_clock


@pytest.mark.parametrize("elapsed", [2.49, 2.51])
def test_registry_from_env_honors_http_deadline_without_runtime_settings(monkeypatch, elapsed):
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_HTTP_DEADLINE_SECONDS", "2.5")
    clock = _control_deadline_clock(monkeypatch, OutboundHttpDeadline)
    response = FakeHttpResponse(
        chunks=(b"art", b"ifact"), on_chunk=lambda _: clock.advance(elapsed / 2)
    )
    registry = registry_from_env(
        http_policy=OutboundHttpPolicy(
            address_resolver=FakeAddressResolver({"store.example": [_PUBLIC_HTTP_IP]}),
        ),
        http_client=FakeSafeHttpClient([response]),
    )
    result = registry.resolve_http_store(_registered_http_target())
    assert response.closed
    assert clock.now == pytest.approx(elapsed)
    if elapsed < 2.5:
        assert result.status is ResolutionStatus.VERIFIED
        assert result.content == b"artifact"
    else:
        assert result.status is ResolutionStatus.UNRESOLVED
        assert result.content is None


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


@pytest.mark.parametrize("backend", ["git", "rclone"])
@pytest.mark.parametrize("elapsed", [2.49, 2.51])
def test_registry_from_env_honors_subprocess_deadline_without_runtime_settings(
    tmp_path, monkeypatch, backend, elapsed
):
    _forbid_real_processes(monkeypatch)
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_SUBPROCESS_DEADLINE_SECONDS", "2.5")
    clock = _control_deadline_clock(monkeypatch, ProcessDeadline)
    steps = (
        [(0, (), b""), (0, (), b""), (0, (b"1\n",), b""), (0, (b"x",), b"")]
        if backend == "git"
        else [(0, (b'{"bytes":1}',), b""), (0, (b"x",), b"")]
    )

    def delay_two_commands(index, _deadline):
        if index < 2:
            clock.advance(elapsed / 2)

    executor = _FakeProcessExecutor(steps, on_run=delay_two_commands)
    registry = registry_from_env(
        git_cache=GitCacheSettings(root=str(tmp_path)),
        git_remote_policy=_git_policy(_GIT_REMOTE),
        rclone_remote_policy=_rclone_policy("lab-onedrive"),
        process_executor=executor,
    )
    if backend == "git":
        result = registry.resolve_git_store(_git_store_target(content_hash=_sha256(b"x")))
    else:
        result = registry.resolve_rclone_store(_rclone_store_target())
    assert clock.now == pytest.approx(elapsed)
    if elapsed < 2.5:
        assert result.status is ResolutionStatus.VERIFIED
        assert result.content == b"x"
    else:
        assert result.status is ResolutionStatus.UNRESOLVED
        assert result.content is None
        assert len(executor.calls) == 2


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
