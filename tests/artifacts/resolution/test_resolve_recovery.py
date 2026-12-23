import os
import subprocess
import time
from typing import cast

import pytest

import lab_tracker.artifact_resolution as artifact_resolution
from lab_tracker.artifact_resolution import (
    LocalFilesystemResolver,
    RecoveryPolicy,
    ResolutionStatus,
    ResolverRegistry,
    default_registry,
    registry_from_env,
)
from lab_tracker.local_filesystem_ports import (
    DirectLocalRecoveryScope,
    DirectLocalRegularFileTarget,
    EnumeratedLocalRegularFileTarget,
    LocalRecoveryEnumerationOutcome,
    LocalRecoveryEnumerationResult,
    LocalRegularFileReadOutcome,
    RegisteredLocalRecoveryScope,
    RegisteredLocalRegularFileTarget,
)
from lab_tracker.local_resolution_budget import (
    MAX_LOCAL_RECOVERY_MAX_DIRECTORIES,
    MAX_LOCAL_RECOVERY_MAX_FILES,
    MAX_LOCAL_RESOLUTION_MAX_READ_BYTES,
    LocalResolutionBudget,
    LocalResolutionLimits,
)
from lab_tracker.models import StoreKind
from tests.artifacts.resolution.helpers import (
    _CallbackLocalFileReader,
    _clean_local_read,
    _complete_local_read,
    _direct_recovery_result,
    _local_ref,
    _local_store_target,
    _registered_recovery_result,
    _sha256,
    _StaticLocalRecoveryEnumerator,
    _store_proof,
    _terminal_local_read,
    _write,
)


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": 1},
        {"max_files": True},
        {"max_files": -1},
        {"max_files": 1.5},
        {"max_files": MAX_LOCAL_RECOVERY_MAX_FILES + 1},
        {"max_directories": True},
        {"max_directories": -1},
        {"max_directories": 1.5},
        {"max_directories": MAX_LOCAL_RECOVERY_MAX_DIRECTORIES + 1},
        {"max_bytes": False},
        {"max_bytes": 0},
        {"max_bytes": 1.5},
        {"max_bytes": MAX_LOCAL_RESOLUTION_MAX_READ_BYTES + 1},
    ],
)
def test_recovery_policy_rejects_coercible_or_out_of_range_limits(overrides):
    with pytest.raises(ValueError, match="Local recovery policy is invalid"):
        RecoveryPolicy(**overrides)


@pytest.mark.parametrize("enabled", [False, True])
def test_local_resolver_rejects_conflicting_recovery_and_read_byte_limits(enabled):
    with pytest.raises(
        ValueError,
        match=r"^Local recovery and resolution byte limits must match\.$",
    ):
        LocalFilesystemResolver(
            recovery=RecoveryPolicy(enabled=enabled, max_bytes=8),
            limits=LocalResolutionLimits(max_read_bytes=9),
        )


@pytest.mark.parametrize("with_recovery", [False, True])
def test_direct_reads_stop_at_the_limit_set_by_either_policy(tmp_path, with_recovery):
    payload = b"12345678"
    path = _write(tmp_path, "data.bin", payload)
    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True, max_bytes=len(payload)) if with_recovery else None,
        limits=None if with_recovery else LocalResolutionLimits(max_read_bytes=len(payload)),
    )
    ref = _local_ref(path, _sha256(payload))
    found = resolver.resolve(ref)
    assert found.status is ResolutionStatus.VERIFIED
    assert found.content == payload

    path.rename(tmp_path / "moved.bin")
    moved = resolver.resolve(ref)
    if with_recovery:
        assert moved.status is ResolutionStatus.VERIFIED
        assert moved.content == payload
    else:
        assert moved.status is ResolutionStatus.UNRESOLVED
        assert moved.content is None

    oversized = payload + b"9"
    path.write_bytes(oversized)
    refused = resolver.resolve(_local_ref(path, _sha256(oversized)))
    assert refused.status is ResolutionStatus.UNRESOLVED
    assert refused.content is None


def test_local_resolution_reuses_one_budget_and_deadline_across_recovery(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    _write(root, "artifact.bin", b"bad")
    expected = b"target"
    _write(root, "match.bin", expected)
    missing = root / "missing" / "artifact.bin"
    seen_budgets: list[LocalResolutionBudget] = []
    seen_deadlines = []
    seen_allowances: list[int] = []
    enumerator = _StaticLocalRecoveryEnumerator(
        _direct_recovery_result(("artifact.bin",), ("match.bin",))
    )

    def read_in_order(target, budget, stdout_consumer):
        seen_budgets.append(budget)
        seen_deadlines.append(budget.deadline)
        seen_allowances.append(budget.remaining_bytes)
        if type(target) is DirectLocalRegularFileTarget:
            assert target.candidate == str(missing)
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        if target.locator == ("artifact.bin",):
            return _complete_local_read(b"bad", budget, stdout_consumer)
        assert target.locator == ("match.bin",)
        return _complete_local_read(expected, budget, stdout_consumer)

    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(
            enabled=True,
            max_files=2,
            max_directories=3,
            max_bytes=12,
        ),
        limits=LocalResolutionLimits(
            max_read_bytes=12,
            deadline_seconds=5,
        ),
        file_reader=_CallbackLocalFileReader(read_in_order),
        recovery_enumerator=enumerator,
    )

    result = resolver.resolve(_local_ref(missing, _sha256(expected)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == expected
    assert len(seen_budgets) == 3
    assert all(budget is seen_budgets[0] for budget in seen_budgets)
    assert all(deadline is seen_deadlines[0] for deadline in seen_deadlines)
    assert seen_allowances == [12, 12, 9]
    assert seen_budgets[0].remaining_bytes == 3
    assert len(enumerator.calls) == 1
    assert enumerator.calls[0]["budget"] is seen_budgets[0]
    assert enumerator.calls[0]["deadline"] is seen_deadlines[0]
    assert type(enumerator.calls[0]["scope"]) is DirectLocalRecoveryScope
    assert enumerator.calls[0]["target_name"] == "artifact.bin"
    assert enumerator.calls[0]["max_files"] == 2
    assert enumerator.calls[0]["max_directories"] == 3


def test_recovery_deadline_after_clean_missing_terminally_aborts_budget(tmp_path):
    _write(tmp_path, "candidate.bin", b"candidate")
    missing = tmp_path / "missing.bin"
    seen_budgets: list[LocalResolutionBudget] = []

    def miss_after_deadline(_target, budget, _stdout_consumer):
        seen_budgets.append(budget)
        result = _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        time.sleep(0.02)
        return result

    result = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True, max_bytes=8),
        file_reader=_CallbackLocalFileReader(miss_after_deadline),
        limits=LocalResolutionLimits(max_read_bytes=8, deadline_seconds=0.001),
    ).resolve(_local_ref(missing, _sha256(b"expected")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(seen_budgets) == 1
    assert seen_budgets[0].remaining_bytes == 0
    assert seen_budgets[0].terminal is True


def test_recovery_enumeration_failure_terminally_aborts_budget(tmp_path):
    missing = tmp_path / "missing.bin"
    seen_budgets: list[LocalResolutionBudget] = []

    def clean_missing(_target, budget, _stdout_consumer):
        seen_budgets.append(budget)
        return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)

    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True, max_bytes=8),
        file_reader=_CallbackLocalFileReader(clean_missing),
        recovery_enumerator=_StaticLocalRecoveryEnumerator(
            LocalRecoveryEnumerationResult(
                LocalRecoveryEnumerationOutcome.FAILED,
                (),
                0,
            )
        ),
        limits=LocalResolutionLimits(max_read_bytes=8),
    )

    result = resolver.resolve(_local_ref(missing, _sha256(b"expected")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(seen_budgets) == 1
    assert seen_budgets[0].remaining_bytes == 0
    assert seen_budgets[0].terminal is True


def test_malformed_recovery_enumeration_is_discarded_before_candidate_reads(tmp_path):
    missing = tmp_path / "missing.bin"
    malformed = _StaticLocalRecoveryEnumerator(cast(LocalRecoveryEnumerationResult, object()))

    def clean_missing(target, budget, _stdout_consumer):
        assert type(target) is DirectLocalRegularFileTarget
        return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)

    reader = _CallbackLocalFileReader(clean_missing)
    result = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=reader,
        recovery_enumerator=malformed,
    ).resolve(_local_ref(missing, _sha256(b"expected")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(reader.calls) == 1
    budget = malformed.calls[0]["budget"]
    assert type(budget) is LocalResolutionBudget
    assert budget.terminal is True


def test_recovery_enumerator_base_exception_aborts_before_propagating(tmp_path):
    class FatalEnumerationSignal(BaseException):
        pass

    class FatalEnumerator:
        def __init__(self, signal):
            self.signal = signal
            self.budgets = []

        def enumerate_recovery_candidates(
            self,
            _scope,
            *,
            target_name,
            max_files,
            max_directories,
            budget,
        ):
            del target_name, max_files, max_directories
            self.budgets.append(budget)
            raise self.signal

    missing = tmp_path / "missing.bin"
    signal = FatalEnumerationSignal()
    enumerator = FatalEnumerator(signal)
    reader_budgets = []

    def clean_missing(_target, budget, _stdout_consumer):
        reader_budgets.append(budget)
        return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)

    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=_CallbackLocalFileReader(clean_missing),
        recovery_enumerator=enumerator,
    )

    with pytest.raises(FatalEnumerationSignal) as caught:
        resolver.resolve(_local_ref(missing, _sha256(b"expected")))

    assert caught.value is signal
    assert enumerator.budgets == reader_budgets
    assert len(enumerator.budgets) == 1
    assert enumerator.budgets[0].terminal is True


def test_local_full_read_limit_is_distinct_from_returned_view_limit(tmp_path):
    data = b"12345678"
    path = _write(tmp_path, "exact-limit.bin", data)
    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        limits=LocalResolutionLimits(max_read_bytes=len(data)),
    )

    exact = resolver.resolve(_local_ref(path, _sha256(data)), max_bytes=1)

    assert exact.status is ResolutionStatus.VERIFIED
    assert exact.content == b"1"
    assert exact.size_bytes == len(data)
    assert exact.truncated is True

    path.write_bytes(data + b"9")
    oversized = resolver.resolve(_local_ref(path, _sha256(data + b"9")), max_bytes=1)

    assert oversized.status is ResolutionStatus.UNRESOLVED
    assert oversized.content is None
    assert oversized.detail == "Failed to read local artifact."


def test_recovery_finds_moved_file_by_hash(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"analysis output that was moved"
    moved = root / "new" / "result.csv"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(data)
    missing = root / "old" / "result.csv"  # never existed here
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.observed_hash == _sha256(data)
    assert result.detail == (
        "Recovered within authorized local roots (differs from reference URI)."
    )


def test_recovery_finds_moved_file_despite_a_dangling_symlink(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"analysis output beside a stale latest link"
    moved = root / "new" / "result.csv"
    moved.parent.mkdir(parents=True)
    moved.write_bytes(data)
    try:
        (root / "latest").symlink_to("run-0042", target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    missing = root / "old" / "result.csv"
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_recovery_caps_selected_range_while_verifying_full_moved_file(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"0123456789"
    moved = _write(root, "moved.bin", data)
    missing = root / "missing.bin"
    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True),
    )

    result = resolver.resolve(
        _local_ref(missing, _sha256(data)),
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert moved.exists()
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)
    assert result.truncated is True
    assert result.detail == (
        "Recovered within authorized local roots (differs from reference URI)."
    )


def test_recovery_finds_renamed_file_by_hash(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"same bytes, different name"
    (root / "result_final.csv").write_bytes(data)
    missing = root / "result.csv"
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_recovery_starts_after_missing_reader_context_has_closed(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"non-reentrant reader recovery"
    candidate = root / "moved.bin"
    candidate.write_bytes(data)
    missing = root / "gone.bin"
    active = False
    enumerator = _StaticLocalRecoveryEnumerator(_direct_recovery_result(("moved.bin",)))

    def non_reentrant_read(target, budget, stdout_consumer):
        nonlocal active
        assert active is False
        active = True
        try:
            if type(target) is DirectLocalRegularFileTarget:
                assert target.candidate == str(missing)
                return _clean_local_read(
                    LocalRegularFileReadOutcome.MISSING,
                    budget,
                )
            assert type(target) is EnumeratedLocalRegularFileTarget
            assert target.locator == ("moved.bin",)
            return _complete_local_read(data, budget, stdout_consumer)
        finally:
            active = False

    reader = _CallbackLocalFileReader(non_reentrant_read)
    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=reader,
        recovery_enumerator=enumerator,
    )

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert len(reader.calls) == 2
    assert len(enumerator.calls) == 1
    assert active is False


def test_recovery_rejects_preference_order_before_reading_any_candidate(tmp_path):
    missing = tmp_path / "gone.bin"
    invalid_order = _StaticLocalRecoveryEnumerator(
        _direct_recovery_result(("fallback.bin",), ("gone.bin",))
    )

    def missing_only(target, budget, _stdout_consumer):
        assert type(target) is DirectLocalRegularFileTarget
        assert target.candidate == str(missing)
        return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)

    reader = _CallbackLocalFileReader(missing_only)
    result = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=reader,
        recovery_enumerator=invalid_order,
    ).resolve(_local_ref(missing, _sha256(b"expected")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(reader.calls) == 1
    assert len(invalid_order.calls) == 1
    budget = invalid_order.calls[0]["budget"]
    assert type(budget) is LocalResolutionBudget
    assert budget.terminal is True


def test_recovery_limit_without_a_match_is_one_opaque_terminal_failure(tmp_path):
    missing = tmp_path / "gone.bin"
    enumerator = _StaticLocalRecoveryEnumerator(
        _direct_recovery_result(
            ("decoy.bin",),
            outcome=LocalRecoveryEnumerationOutcome.LIMIT_REACHED,
        )
    )

    def read_decoy(target, budget, stdout_consumer):
        if type(target) is DirectLocalRegularFileTarget:
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        assert target.locator == ("decoy.bin",)
        return _complete_local_read(b"decoy", budget, stdout_consumer)

    result = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True, max_files=1),
        file_reader=_CallbackLocalFileReader(read_decoy),
        recovery_enumerator=enumerator,
    ).resolve(_local_ref(missing, _sha256(b"expected")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    budget = enumerator.calls[0]["budget"]
    assert type(budget) is LocalResolutionBudget
    assert budget.terminal is True


def test_recovery_may_verify_a_preferred_match_at_the_enumeration_limit(tmp_path):
    data = b"matching bounded candidate"
    missing = tmp_path / "gone.bin"
    enumerator = _StaticLocalRecoveryEnumerator(
        _direct_recovery_result(
            ("gone.bin",),
            outcome=LocalRecoveryEnumerationOutcome.LIMIT_REACHED,
        )
    )

    def read_match(target, budget, stdout_consumer):
        if type(target) is DirectLocalRegularFileTarget:
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        assert target.locator == ("gone.bin",)
        return _complete_local_read(data, budget, stdout_consumer)

    result = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True, max_files=1),
        file_reader=_CallbackLocalFileReader(read_match),
        recovery_enumerator=enumerator,
    ).resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_registered_recovery_uses_only_the_retained_store_scope(tmp_path):
    store_root = tmp_path / "store"
    store_root.mkdir()
    data = b"registered recovery candidate"
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "old/result.bin", _sha256(data))
    enumerator = _StaticLocalRecoveryEnumerator(
        _registered_recovery_result(
            str(store_root),
            ("moved", "result.bin"),
        )
    )

    def read_registered(target, budget, stdout_consumer):
        assert type(target) is RegisteredLocalRegularFileTarget
        assert target.store_root == str(store_root)
        if target.locator == ("old", "result.bin"):
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert target.locator == ("moved", "result.bin")
        return _complete_local_read(data, budget, stdout_consumer)

    registry = default_registry(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True, max_bytes=len(data)),
        local_resolution_limits=LocalResolutionLimits(max_read_bytes=len(data)),
        local_file_reader=_CallbackLocalFileReader(read_registered),
        local_recovery_enumerator=enumerator,
    )
    result = registry.resolve_prepared(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert len(enumerator.calls) == 1
    scope = enumerator.calls[0]["scope"]
    assert type(scope) is RegisteredLocalRecoveryScope
    assert scope.store_root == str(store_root)
    assert enumerator.calls[0]["target_name"] == "result.bin"


def test_registered_recovery_rejects_a_candidate_from_another_store_before_read(
    tmp_path,
):
    store_root = tmp_path / "store"
    sibling_root = tmp_path / "sibling"
    store_root.mkdir()
    sibling_root.mkdir()
    data = b"must remain store-confined"
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(proof, "old/result.bin", _sha256(data))
    enumerator = _StaticLocalRecoveryEnumerator(
        _registered_recovery_result(
            str(sibling_root),
            ("result.bin",),
        )
    )

    def missing_only(candidate, budget, _stdout_consumer):
        assert type(candidate) is RegisteredLocalRegularFileTarget
        assert candidate.store_root == str(store_root)
        assert candidate.locator == ("old", "result.bin")
        return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)

    reader = _CallbackLocalFileReader(missing_only)
    result = ResolverRegistry(
        [
            LocalFilesystemResolver(
                allowed_roots=[tmp_path],
                recovery=RecoveryPolicy(enabled=True),
                file_reader=reader,
                recovery_enumerator=enumerator,
            )
        ]
    ).resolve_local_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Failed to read local artifact."
    assert len(reader.calls) == 1
    budget = enumerator.calls[0]["budget"]
    assert type(budget) is LocalResolutionBudget
    assert budget.terminal is True


def test_recovery_application_never_inspects_host_paths(
    tmp_path,
    monkeypatch,
):
    data = b"broker-owned traversal"
    missing = tmp_path / "gone.bin"
    reference = _local_ref(missing, _sha256(data))
    enumerator = _StaticLocalRecoveryEnumerator(_direct_recovery_result(("moved.bin",)))

    def read_candidate(target, budget, stdout_consumer):
        if type(target) is DirectLocalRegularFileTarget:
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        return _complete_local_read(data, budget, stdout_consumer)

    def unexpected_path_inspection(*_args, **_kwargs):
        raise AssertionError("application inspected a host path")

    resolver = LocalFilesystemResolver(
        allowed_roots=[tmp_path],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=_CallbackLocalFileReader(read_candidate),
        recovery_enumerator=enumerator,
    )
    monkeypatch.setattr(artifact_resolution.os, "walk", unexpected_path_inspection)
    monkeypatch.setattr(artifact_resolution.os, "scandir", unexpected_path_inspection)
    monkeypatch.setattr(artifact_resolution.os, "stat", unexpected_path_inspection)
    monkeypatch.setattr(
        artifact_resolution.os.path,
        "realpath",
        unexpected_path_inspection,
    )

    result = resolver.resolve(reference)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_recovery_disabled_by_default_stays_unresolved(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"present but recovery off"
    (root / "moved.bin").write_bytes(data)
    missing = root / "gone.bin"
    resolver = LocalFilesystemResolver(allowed_roots=[root])  # recovery defaults off

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "not found" in (result.detail or "").lower()


def test_enabled_recovery_rejects_roots_that_cannot_fit_one_helper_request():
    if os.name == "nt":
        long_roots = [rf"C:\{'a' * 200}\{index:02d}{'b' * 190}" for index in range(64)]
    else:
        long_roots = [f"/{'a' * 200}/{index:02d}{'b' * 190}" for index in range(64)]

    with pytest.raises(
        ValueError,
        match="roots exceed the bounded helper request limit",
    ):
        LocalFilesystemResolver(
            allowed_roots=long_roots,
            recovery=RecoveryPolicy(enabled=True),
        )

    LocalFilesystemResolver(
        allowed_roots=long_roots,
        recovery=RecoveryPolicy(enabled=False),
    )


def test_recovery_requires_allowed_roots(tmp_path):
    # Enabled but unscoped: must not walk the whole filesystem.
    data = b"unscoped recovery is refused"
    (tmp_path / "present.bin").write_bytes(data)
    missing = tmp_path / "gone.bin"
    resolver = LocalFilesystemResolver(recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_recovery_never_reads_outside_allowed_roots(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"secret bytes outside the store"
    outside = tmp_path / "elsewhere" / "secret.bin"
    outside.parent.mkdir()
    outside.write_bytes(data)
    missing = root / "gone.bin"
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_recovery_prunes_symlinked_directories_outside_allowed_roots(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    outside = tmp_path / "private"
    outside.mkdir()
    data = b"matching bytes outside the recovery boundary"
    _write(outside, "moved.bin", data)
    link = root / "linked-private"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")
    missing = root / "gone.bin"
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None


def test_recovery_does_not_falsely_match_same_name_different_bytes(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    (root / "result.csv").write_bytes(b"a decoy with the same name")
    missing = root / "sub" / "result.csv"
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(b"the real content")))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_recovery_deduplicates_canonical_root_aliases(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    alias = tmp_path / "store-alias"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")
    target_root = tmp_path / "second-store"
    target_root.mkdir()
    (root / "result.csv").write_bytes(b"same-name decoy")
    data = b"matching result in the later root"
    (target_root / "result.csv").write_bytes(data)
    missing = root / "missing" / "result.csv"
    resolver = LocalFilesystemResolver(
        allowed_roots=[alias, root, target_root],
        recovery=RecoveryPolicy(enabled=True, max_files=2),
    )

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows directory junctions")
def test_windows_local_store_direct_safe_junction_verifies(tmp_path):
    store_root = tmp_path / "store"
    target_parent = store_root / "target-parent"
    target_parent.mkdir(parents=True)
    data = b"safe bytes through in-store junction"
    _write(target_parent, "artifact.bin", data)
    junction = store_root / "safe-junction"
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target_parent)],
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 0, (
        f"mklink /J failed: stdout={completed.stdout!r} stderr={completed.stderr!r}"
    )
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    target = _local_store_target(
        proof,
        "safe-junction/artifact.bin",
        _sha256(data),
    )

    result = ResolverRegistry(
        [LocalFilesystemResolver(allowed_roots=[tmp_path])]
    ).resolve_local_store(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.uri == "store://store/safe-junction/artifact.bin"


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="requires Windows directory junctions")
def test_windows_recovery_never_descends_through_junction_escape(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    outside = tmp_path / "private"
    outside.mkdir()
    data = b"matching bytes outside the recovery boundary"
    outside_file = _write(outside, "moved.bin", data)
    junction = root / "mounted-private"
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        check=False,
        text=True,
    )
    assert completed.returncode == 0, (
        f"mklink /J failed: stdout={completed.stdout!r} stderr={completed.stderr!r}"
    )
    missing = root / "gone.bin"
    resolver = LocalFilesystemResolver(allowed_roots=[root], recovery=RecoveryPolicy(enabled=True))

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert outside_file.exists()
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None


def test_recovery_respects_byte_budget(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"z" * 1024
    (root / "moved.bin").write_bytes(data)
    missing = root / "gone.bin"
    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True, max_bytes=16),
    )

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_recovery_enforces_remaining_budget_when_open_file_grows(tmp_path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    candidate = root / "moved.bin"
    candidate.write_bytes(b"scan-visible placeholder")
    missing = root / "gone.bin"
    grown = b"g" * 64
    enumerator = _StaticLocalRecoveryEnumerator(_direct_recovery_result(("moved.bin",)))

    def reject_growth_past_reservation(target, budget, stdout_consumer):
        if type(target) is DirectLocalRegularFileTarget:
            assert target.candidate == str(missing)
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        assert target.locator == ("moved.bin",)
        assert len(grown) > budget.remaining_bytes
        return _terminal_local_read(budget, stdout_consumer)

    def unexpected_pathname_size(_path):
        raise AssertionError("recovery used a pathname size preflight")

    monkeypatch.setattr(
        "lab_tracker.artifact_resolution.os.path.getsize",
        unexpected_pathname_size,
    )
    reader = _CallbackLocalFileReader(reject_growth_past_reservation)
    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True, max_bytes=8),
        file_reader=reader,
        recovery_enumerator=enumerator,
    )

    result = resolver.resolve(_local_ref(missing, _sha256(grown)))

    assert len(reader.calls) == 2
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None


def test_recovery_debits_partial_reads_that_end_in_io_failure(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    first = root / "first.bin"
    second = root / "second.bin"
    first.touch()
    second.touch()
    missing = root / "gone.bin"
    opened_candidates: list[tuple[str, ...]] = []
    enumerator = _StaticLocalRecoveryEnumerator(
        _direct_recovery_result(("first.bin",), ("second.bin",))
    )

    def fail_after_partial_read(target, budget, stdout_consumer):
        if type(target) is DirectLocalRegularFileTarget:
            assert target.candidate == str(missing)
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        opened_candidates.append(target.locator)
        return _terminal_local_read(
            budget,
            stdout_consumer,
            partial=b"x" * 8,
        )

    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True, max_files=2, max_bytes=8),
        file_reader=_CallbackLocalFileReader(fail_after_partial_read),
        recovery_enumerator=enumerator,
    )

    result = resolver.resolve(_local_ref(missing, _sha256(b"not present")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert opened_candidates == [("first.bin",)]


def test_recovery_hashes_opened_stream_without_reopening_candidate(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    recorded = b"recorded recovery bytes"
    replacement = b"replacement candidate bytes"
    candidate = root / "moved.bin"
    candidate.write_bytes(recorded)
    missing = root / "gone.bin"
    enumerator = _StaticLocalRecoveryEnumerator(_direct_recovery_result(("moved.bin",)))

    def read_retained_recovery_handle(target, budget, stdout_consumer):
        if type(target) is DirectLocalRegularFileTarget:
            assert target.candidate == str(missing)
            return _clean_local_read(LocalRegularFileReadOutcome.MISSING, budget)
        assert type(target) is EnumeratedLocalRegularFileTarget
        assert target.locator == ("moved.bin",)
        candidate.write_bytes(replacement)
        return _complete_local_read(recorded, budget, stdout_consumer)

    reader = _CallbackLocalFileReader(read_retained_recovery_handle)
    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True),
        file_reader=reader,
        recovery_enumerator=enumerator,
    )

    result = resolver.resolve(_local_ref(missing, _sha256(recorded)))

    assert candidate.read_bytes() == replacement
    assert len(reader.calls) == 2
    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == recorded


def test_recovery_respects_file_budget(tmp_path):
    root = tmp_path / "store"
    root.mkdir()
    data = b"budget exhausted before hashing"
    (root / "result.csv").write_bytes(data)
    missing = root / "sub" / "result.csv"
    resolver = LocalFilesystemResolver(
        allowed_roots=[root],
        recovery=RecoveryPolicy(enabled=True, max_files=0),
    )

    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED


def test_registry_from_env_enables_recovery(tmp_path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    data = b"recovery wired through the environment"
    (root / "moved.bin").write_bytes(data)
    missing = root / "gone.bin"
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_ALLOWED_ROOTS", str(root))
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_RECOVERY", "1")

    registry = registry_from_env()
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )
    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_registry_from_env_recovery_off_by_default(tmp_path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    data = b"present but env flag unset"
    (root / "moved.bin").write_bytes(data)
    missing = root / "gone.bin"
    monkeypatch.setenv("LAB_TRACKER_RESOLVER_ALLOWED_ROOTS", str(root))
    monkeypatch.delenv("LAB_TRACKER_RESOLVER_RECOVERY", raising=False)

    registry = registry_from_env()
    resolver = next(
        candidate
        for candidate in registry._resolvers
        if isinstance(candidate, LocalFilesystemResolver)
    )
    result = resolver.resolve(_local_ref(missing, _sha256(data)))

    assert result.status is ResolutionStatus.UNRESOLVED


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("LAB_TRACKER_RESOLVER_RECOVERY", "sometimes"),
        ("LAB_TRACKER_RESOLVER_RECOVERY_MAX_FILES", "0"),
        ("LAB_TRACKER_RESOLVER_RECOVERY_MAX_FILES", "1.5"),
        (
            "LAB_TRACKER_RESOLVER_RECOVERY_MAX_FILES",
            str(MAX_LOCAL_RECOVERY_MAX_FILES + 1),
        ),
        ("LAB_TRACKER_RESOLVER_RECOVERY_MAX_DIRECTORIES", "0"),
        ("LAB_TRACKER_RESOLVER_RECOVERY_MAX_DIRECTORIES", "1.5"),
        (
            "LAB_TRACKER_RESOLVER_RECOVERY_MAX_DIRECTORIES",
            str(MAX_LOCAL_RECOVERY_MAX_DIRECTORIES + 1),
        ),
        ("LAB_TRACKER_RESOLVER_RECOVERY_MAX_BYTES", "0"),
        (
            "LAB_TRACKER_RESOLVER_RECOVERY_MAX_BYTES",
            str(MAX_LOCAL_RESOLUTION_MAX_READ_BYTES + 1),
        ),
    ],
)
def test_registry_from_env_rejects_invalid_local_recovery_controls(
    monkeypatch,
    variable,
    value,
):
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValueError, match=variable):
        registry_from_env()
