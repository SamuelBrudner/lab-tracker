import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import lab_tracker.artifact_resolution as artifact_resolution
from lab_tracker.artifact_resolution import (
    GitCompleted,
    GitResolver,
    LocalFilesystemResolver,
    ResolutionStatus,
    ResolverRegistry,
    default_registry,
    registry_from_env,
)
from lab_tracker.git_remote_policy import (
    GitRemotePolicy,
)
from lab_tracker.models import ExternalArtifactReference, StoreKind
from lab_tracker.outbound_http import (
    OutboundHttpPolicy,
)
from tests.support.artifact_resolution import (
    _GIT_REMOTE,
    _fake_git_runner,
    _FakeProcessExecutor,
    _git_policy,
    _git_resolver,
    _git_store_target,
    _sha256,
)
from tests.support.http import (
    FakeClock,
)


def _git_ref(
    content_hash: str,
    *,
    commit: str = "a" * 40,
    path: str = "analysis/run.py",
    remote: str = _GIT_REMOTE,
    source_system: str = "git",
) -> ExternalArtifactReference:
    return ExternalArtifactReference(
        source_system=source_system,
        uri=f"git+{remote}#{commit}:{path}",
        content_hash=content_hash,
    )


def test_scoped_git_resolver_uses_exact_object_format_and_separate_caches(
    tmp_path,
):
    sha1_data = b"sha1 registered artifact"
    sha256_data = b"sha256 registered artifact"
    sha1_id = "a" * 40
    sha256_id = "b" * 64
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (f"{len(sha1_data)}\n".encode(),), b""),
            (0, (sha1_data,), b""),
            (0, (), b""),
            (0, (), b""),
            (0, (f"{len(sha256_data)}\n".encode(),), b""),
            (0, (sha256_data,), b""),
        ]
    )
    resolver = _git_resolver(executor=executor, cache_root=tmp_path)
    sha1_target = _git_store_target(
        object_id=sha1_id,
        content_hash=_sha256(sha1_data),
    )
    sha256_target = _git_store_target(
        object_id=sha256_id,
        content_hash=_sha256(sha256_data),
    )

    sha1_result = resolver.resolve_within_git_store(
        sha1_target,
        byte_range=(2, 9),
    )
    sha256_result = resolver.resolve_within_git_store(sha256_target)

    assert sha1_result.status is ResolutionStatus.VERIFIED
    assert sha1_result.content == sha1_data[2:9]
    assert sha1_result.uri == sha1_target.logical_reference.uri
    assert sha256_result.status is ResolutionStatus.VERIFIED
    assert sha256_result.content == sha256_data
    assert sha256_result.uri == sha256_target.logical_reference.uri

    sha1_calls = executor.calls[:5]
    sha256_calls = executor.calls[5:]
    sha1_init = next(call for call in sha1_calls if "init" in call["command"])
    sha256_init = next(call for call in sha256_calls if "init" in call["command"])
    assert sha1_init["command"][-3:] == [
        "init",
        "-q",
        "--object-format=sha1",
    ]
    assert sha256_init["command"][-3:] == [
        "init",
        "-q",
        "--object-format=sha256",
    ]
    assert next(call["command"] for call in sha1_calls if "fetch" in call["command"])[-3:] == [
        "--",
        _GIT_REMOTE,
        sha1_id,
    ]
    assert next(call["command"] for call in sha256_calls if "fetch" in call["command"])[-3:] == [
        "--",
        _GIT_REMOTE,
        sha256_id,
    ]

    def expected_cache(object_format: str) -> str:
        identity = f"{object_format}\0{_GIT_REMOTE}"
        digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
        return os.fspath(tmp_path / f"{object_format}-{digest}")

    sha1_cwd = expected_cache("sha1")
    sha256_cwd = expected_cache("sha256")
    assert sha1_cwd != sha256_cwd
    assert {call["cwd"] for call in sha1_calls} == {sha1_cwd}
    assert {call["cwd"] for call in sha256_calls} == {sha256_cwd}
    assert Path(sha1_cwd).is_dir()
    assert Path(sha256_cwd).is_dir()
    assert len({id(call["deadline"]) for call in sha1_calls}) == 1
    assert len({id(call["deadline"]) for call in sha256_calls}) == 1
    assert sha1_calls[0]["deadline"] is not sha256_calls[0]["deadline"]


def test_scoped_git_resolver_reports_drift_with_logical_identity(tmp_path):
    target = _git_store_target(content_hash=_sha256(b"recorded"))
    resolver = _git_resolver(
        runner=_fake_git_runner(blob=b"actual"),
        cache_root=tmp_path,
    )

    result = resolver.resolve_within_git_store(target)

    assert result.status is ResolutionStatus.DRIFTED
    assert result.uri == target.logical_reference.uri
    assert result.observed_hash == _sha256(b"actual")
    assert result.content is None
    assert _GIT_REMOTE not in str(result.to_json_dict())


def test_scoped_git_resolver_uses_one_total_deadline(tmp_path):
    clock = FakeClock()

    def consume_budget(_index, _deadline):
        clock.advance(0.3)

    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (b"1\n",), b""),
            (0, (b"x",), b""),
        ],
        on_run=consume_budget,
    )
    target = _git_store_target(content_hash=_sha256(b"x"))
    result = _git_resolver(
        executor=executor,
        cache_root=tmp_path,
        deadline_seconds=1.0,
        clock=clock,
    ).resolve_within_git_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == target.logical_reference.uri
    assert result.detail == "Git artifact resolution failed."
    assert len(executor.calls) == 4
    assert len({id(call["deadline"]) for call in executor.calls}) == 1


def test_scoped_git_resolver_never_parses_a_generic_git_locator(
    tmp_path,
    monkeypatch,
):
    data = b"typed target"
    target = _git_store_target(content_hash=_sha256(data))

    def unexpected_generic_parse(_uri):
        raise AssertionError("registered target reached generic Git URI parsing")

    monkeypatch.setattr(
        artifact_resolution,
        "_parse_git_locator",
        unexpected_generic_parse,
    )

    result = _git_resolver(
        runner=_fake_git_runner(blob=data),
        cache_root=tmp_path,
    ).resolve_within_git_store(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.uri == target.logical_reference.uri


def test_scoped_git_policy_denial_precedes_executor_and_cache_construction(
    tmp_path,
    monkeypatch,
):
    target = _git_store_target(content_hash=_sha256(b"x"))
    cache_root = tmp_path / "must-not-exist"

    def unexpected_executor():
        raise AssertionError("policy denial constructed a process executor")

    def unexpected_cache_creation(*_args, **_kwargs):
        raise AssertionError("policy denial touched the Git cache")

    monkeypatch.setattr(
        artifact_resolution,
        "BoundedSubprocessExecutor",
        unexpected_executor,
    )
    monkeypatch.setattr(artifact_resolution.os, "makedirs", unexpected_cache_creation)
    resolver = GitResolver(
        cache_root=cache_root,
        remote_policy=_git_policy("https://allowed.example/"),
    )

    result = resolver.resolve_within_git_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == target.logical_reference.uri
    assert result.detail == "Remote is not in the git resolver allowlist."
    assert not cache_root.exists()


def test_direct_generic_head_retains_legacy_init_and_cache_identity(tmp_path):
    data = b"legacy mutable direct reference"
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (f"{len(data)}\n".encode(),), b""),
            (0, (data,), b""),
        ]
    )

    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(
        _git_ref(_sha256(data), commit="HEAD")
    )

    assert result.status is ResolutionStatus.VERIFIED
    init = next(call for call in executor.calls if "init" in call["command"])
    assert init["command"][-2:] == ["init", "-q"]
    assert not any(argument.startswith("--object-format=") for argument in init["command"])
    fetch = next(call for call in executor.calls if "fetch" in call["command"])
    assert fetch["command"][-3:] == ["--", _GIT_REMOTE, "HEAD"]
    legacy_digest = hashlib.sha256(_GIT_REMOTE.encode()).hexdigest()[:16]
    legacy_cache = os.fspath(tmp_path / legacy_digest)
    assert {call["cwd"] for call in executor.calls} == {legacy_cache}
    assert Path(legacy_cache).is_dir()


def test_git_resolver_verifies_blob(tmp_path):
    data = b"import numpy as np  # the pinned analysis script"
    resolver = _git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path)

    result = resolver.resolve(_git_ref(_sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.size_bytes == len(data)
    assert result.observed_hash == _sha256(data)
    assert result.content_type == "text/x-python"


def test_git_resolver_reports_drift_on_mismatch(tmp_path):
    resolver = _git_resolver(runner=_fake_git_runner(blob=b"actual"), cache_root=tmp_path)

    result = resolver.resolve(_git_ref(_sha256(b"what the graph recorded")))

    assert result.status is ResolutionStatus.DRIFTED
    assert result.observed_hash == _sha256(b"actual")
    assert result.content is None
    assert result.returned_bytes == 0
    assert result.detail is not None


def test_git_resolver_missing_object_is_unresolved(tmp_path):
    resolver = _git_resolver(
        runner=_fake_git_runner(blob=None, cat_returncode=128), cache_root=tmp_path
    )

    result = resolver.resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."


def test_git_resolver_fetch_failure_is_unresolved(tmp_path):
    resolver = _git_resolver(
        runner=_fake_git_runner(blob=None, fetch_returncode=128), cache_root=tmp_path
    )

    result = resolver.resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."


def test_git_resolver_unverifiable_hash_is_unresolved(tmp_path):
    resolver = _git_resolver(runner=_fake_git_runner(blob=b"data"), cache_root=tmp_path)

    result = resolver.resolve(_git_ref("datalad-key:MD5E-s4--abc"))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "datalad-key" in (result.detail or "")


def test_git_resolver_bad_locator_is_unresolved(tmp_path):
    resolver = _git_resolver(runner=_fake_git_runner(blob=b"data"), cache_root=tmp_path)
    ref = ExternalArtifactReference(
        source_system="git",
        uri=f"git+{_GIT_REMOTE}",  # no #<commit>:<path>
        content_hash=_sha256(b"data"),
    )

    result = resolver.resolve(ref)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "not a git locator" in (result.detail or "")


def test_git_resolver_missing_binary_is_unresolved(tmp_path):
    def runner(args):
        raise OSError("git not found")

    result = _git_resolver(runner=runner, cache_root=tmp_path).resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."


def test_git_executor_streams_blob_under_one_deadline(tmp_path):
    data = b"streamed git blob"
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (f"{len(data)}\n".encode(),), b""),
            (0, (b"streamed ", b"git blob"), b""),
        ]
    )
    resolver = _git_resolver(
        executor=executor,
        cache_root=tmp_path,
        max_fetch_bytes=len(data),
    )

    result = resolver.resolve(_git_ref(_sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert executor.calls[-1]["streaming"] is True
    assert executor.calls[-1]["stdout_limit_bytes"] == len(data)
    assert len({id(call["deadline"]) for call in executor.calls}) == 1
    assert all(call["env"]["GIT_TERMINAL_PROMPT"] == "0" for call in executor.calls)
    assert all(call["env"]["GIT_ALLOW_PROTOCOL"] == "https:ssh:git" for call in executor.calls)
    assert len({id(call["env"]) for call in executor.calls}) == 1
    assert len({call["cwd"] for call in executor.calls}) == 1
    operation_cwd = executor.calls[0]["cwd"]
    assert executor.calls[0]["env"]["GIT_CEILING_DIRECTORIES"] == os.path.dirname(
        os.path.realpath(operation_cwd)
    )
    config_prefix = [
        "git",
        "-c",
        "http.followRedirects=false",
        "-c",
        f"http.{_GIT_REMOTE}.followRedirects=false",
    ]
    assert all(call["command"][: len(config_prefix)] == config_prefix for call in executor.calls)
    preflight = next(call["command"] for call in executor.calls if "ls-remote" in call["command"])
    assert preflight[-4:] == ["ls-remote", "--get-url", "--", _GIT_REMOTE]
    fetch = next(call["command"] for call in executor.calls if "fetch" in call["command"])
    assert fetch[-3:] == ["--", _GIT_REMOTE, "a" * 40]


def test_git_executor_uses_one_environment_snapshot_across_preflight(
    tmp_path,
    monkeypatch,
):
    data = b"stable environment"
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def mutate_ambient_environment(index, _deadline):
        if index == 1:  # ls-remote --get-url preflight
            monkeypatch.setenv("GIT_TERMINAL_PROMPT", "ask")
            monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ext:file")

    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (f"{len(data)}\n".encode(),), b""),
            (0, (data,), b""),
        ],
        on_run=mutate_ambient_environment,
    )

    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(_git_ref(_sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert len({id(call["env"]) for call in executor.calls}) == 1
    assert all(call["env"]["GIT_TERMINAL_PROMPT"] == "0" for call in executor.calls)
    assert all(call["env"]["GIT_ALLOW_PROTOCOL"] == "https:ssh:git" for call in executor.calls)


def test_git_actual_blob_growth_over_cap_discards_partial_result(tmp_path):
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (b"2\n",), b""),
            (0, (b"ab", b"secret-growth"), b""),
        ]
    )
    result = _git_resolver(
        executor=executor,
        cache_root=tmp_path,
        max_fetch_bytes=2,
    ).resolve(_git_ref(_sha256(b"ab"), path="private/result.bin"))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert result.observed_hash is None
    assert result.size_bytes is None
    assert result.detail == "Git artifact resolution failed."
    assert result.to_json_dict()["uri"] == "git+[redacted]"


def test_git_process_failure_redacts_remote_path_and_stderr(tmp_path):
    secret = "private-target-and-stderr"
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (128, (), f"fatal: {secret}".encode()),
        ]
    )
    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(
        _git_ref(
            _sha256(b"x"),
            path=f"private/{secret}.bin",
        )
    )

    serialized = str(result.to_json_dict())
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert secret not in serialized
    assert "example.com" not in serialized


def test_git_runner_arbitrary_exception_is_redacted(tmp_path):
    secret = "runner-secret-that-must-not-escape"

    def runner(_args):
        raise KeyError(secret)

    result = _git_resolver(runner=runner, cache_root=tmp_path).resolve(_git_ref(_sha256(b"x")))

    serialized = str(result.to_json_dict())
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert secret not in serialized
    assert _GIT_REMOTE not in serialized


@pytest.mark.parametrize(
    "remote",
    [
        "https://user:embedded-token@example.com/private.git",
        "https://example.com/private.git?token=embedded-token",
    ],
)
def test_git_rejects_embedded_credentials_before_spawn(tmp_path, remote):
    secret = "embedded-token"
    executor = _FakeProcessExecutor([])
    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(
        _git_ref(
            _sha256(b"x"),
            remote=remote,
        )
    )

    serialized = str(result.to_json_dict())
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Remote is not in the git resolver allowlist."
    assert executor.calls == []
    assert secret not in serialized


def test_git_allows_ssh_routing_username(tmp_path):
    data = b"ssh-routed blob"
    remote = "ssh://git@example.com/org/repo.git"
    result = _git_resolver(
        runner=_fake_git_runner(blob=data),
        cache_root=tmp_path,
        remote_policy=_git_policy(remote),
    ).resolve(
        _git_ref(
            _sha256(data),
            remote=remote,
        )
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_git_deadline_is_not_reset_between_commands(tmp_path):
    clock = FakeClock()

    def consume_budget(_index, _deadline):
        clock.advance(0.3)

    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (b"1\n",), b""),
            (0, (b"x",), b""),
        ],
        on_run=consume_budget,
    )
    result = _git_resolver(
        executor=executor,
        cache_root=tmp_path,
        deadline_seconds=1.0,
        clock=clock,
    ).resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert len(executor.calls) == 4
    assert len({id(call["deadline"]) for call in executor.calls}) == 1


@pytest.mark.parametrize("size_output", [b"not-a-size\n", b"-1\n", b"\xff\n"])
def test_git_malformed_object_size_is_generic_unresolved(tmp_path, size_output):
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (size_output,), b"private diagnostic"),
        ]
    )
    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert result.observed_hash is None
    assert result.content is None


def test_git_excessive_integer_metadata_is_generic_unresolved(tmp_path):
    executor = _FakeProcessExecutor(
        [
            (0, (), b""),
            (0, (), b""),
            (0, (b"9" * 5000,), b"private diagnostic"),
        ]
    )

    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert result.observed_hash is None
    assert result.content is None


def test_git_rejects_control_character_before_spawn(tmp_path):
    executor = _FakeProcessExecutor([])
    ref = ExternalArtifactReference(
        source_system="git",
        uri=f"git+https://example.com/repo.git#{'a' * 40}:private/\x00secret",
        content_hash=_sha256(b"x"),
    )

    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(ref)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Reference URI is not a git locator."
    assert result.to_json_dict()["uri"] == "git+[redacted]"
    assert executor.calls == []


def test_git_rejects_ambiguous_process_seams(tmp_path):
    with pytest.raises(ValueError, match="either runner or executor"):
        _git_resolver(
            runner=_fake_git_runner(blob=b"x"),
            executor=_FakeProcessExecutor([]),
            cache_root=tmp_path,
        )


def test_git_resolver_truncates_payload_but_verifies(tmp_path):
    data = b"y" * 100
    resolver = _git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path)

    result = resolver.resolve(_git_ref(_sha256(data)), max_bytes=10)

    assert result.status is ResolutionStatus.VERIFIED  # full blob hashed
    assert result.truncated is True
    assert result.content == data[:10]
    assert result.size_bytes == len(data)


def test_git_resolver_returns_byte_range_slice(tmp_path):
    data = b"0123456789abcdef"
    resolver = _git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path)

    result = resolver.resolve(_git_ref(_sha256(data)), byte_range=(4, 8))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data[4:8]


def test_git_resolver_caps_a_requested_byte_range_but_verifies(tmp_path):
    data = b"0123456789abcdef"
    resolver = _git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path)

    result = resolver.resolve(
        _git_ref(_sha256(data)),
        max_bytes=2,
        byte_range=(4, 10),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"45"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)


def test_scoped_git_resolver_caps_a_requested_byte_range_but_verifies(tmp_path):
    data = b"0123456789abcdef"
    resolver = _git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path)
    target = _git_store_target(content_hash=_sha256(data))

    result = resolver.resolve_within_git_store(
        target,
        max_bytes=2,
        byte_range=(4, 10),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"45"
    assert result.observed_hash == _sha256(data)
    assert result.size_bytes == len(data)
    assert result.uri == target.logical_reference.uri


def test_git_resolver_can_resolve_by_source_system_and_scheme():
    resolver = _git_resolver(runner=_fake_git_runner(blob=b""))

    assert resolver.can_resolve(_git_ref(_sha256(b""))) is True
    # A git+ URI is recognised even under a different source_system.
    assert resolver.can_resolve(_git_ref(_sha256(b""), source_system="other")) is True
    assert (
        resolver.can_resolve(
            ExternalArtifactReference(
                source_system="local",
                uri="file:///tmp/x",
                content_hash=_sha256(b""),
            )
        )
        is False
    )


def test_registry_dispatches_git(tmp_path):
    data = b"pinned code"
    registry = ResolverRegistry(
        [
            LocalFilesystemResolver(),
            _git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path),
        ]
    )
    target = _git_store_target(content_hash=_sha256(data))

    result = registry.resolve_prepared(target)

    assert result.status is ResolutionStatus.VERIFIED


def test_default_capabilities_for_git():
    from lab_tracker.models import StoreCapability, default_store_capabilities

    assert default_store_capabilities(StoreKind.GIT) == [
        StoreCapability.BYTES_BY_PATH,
        StoreCapability.BYTE_RANGE,
        StoreCapability.VERSIONED_SNAPSHOT,
    ]


def test_git_resolver_refuses_remote_not_in_allowlist(tmp_path):
    runner = _fake_git_runner(blob=b"data")
    resolver = _git_resolver(
        runner=runner,
        cache_root=tmp_path,
        remote_policy=_git_policy("https://allowed.example/"),
    )

    result = resolver.resolve(_git_ref(_sha256(b"data")))  # remote example.com

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (result.detail or "")
    assert runner.calls == []  # refused before any git subprocess
    assert list(tmp_path.iterdir()) == []


def test_git_resolver_default_policy_denies_before_cache_or_executor(tmp_path):
    executor = _FakeProcessExecutor([])
    resolver = GitResolver(executor=executor, cache_root=tmp_path)

    result = resolver.resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Remote is not in the git resolver allowlist."
    assert executor.calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "raw_remote",
    [f" {_GIT_REMOTE}", f"{_GIT_REMOTE} "],
    ids=["leading-space", "trailing-space"],
)
def test_git_resolver_does_not_strip_remote_before_authorization(
    tmp_path,
    raw_remote,
):
    executor = _FakeProcessExecutor([])
    result = _git_resolver(executor=executor, cache_root=tmp_path).resolve(
        _git_ref(_sha256(b"x"), remote=raw_remote)
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Remote is not in the git resolver allowlist."
    assert executor.calls == []
    assert list(tmp_path.iterdir()) == []


def test_git_resolver_allows_remote_in_allowlist_by_prefix(tmp_path):
    data = b"allowed remote payload"
    resolver = _git_resolver(
        runner=_fake_git_runner(blob=data),
        cache_root=tmp_path,
        remote_policy=_git_policy("https://example.com/"),
    )

    result = resolver.resolve(_git_ref(_sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data


def test_git_resolver_passes_only_policy_canonical_remote_to_git(tmp_path):
    data = b"canonicalized remote"
    raw_remote = "HTTPS://EXAMPLE.COM:443/org/repo.git"
    runner = _fake_git_runner(blob=data)

    result = _git_resolver(runner=runner, cache_root=tmp_path).resolve(
        _git_ref(_sha256(data), remote=raw_remote)
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert all(raw_remote not in call for call in runner.calls)
    preflight = next(call for call in runner.calls if "ls-remote" in call)
    assert preflight[-4:] == ["ls-remote", "--get-url", "--", _GIT_REMOTE]
    fetch = next(call for call in runner.calls if "fetch" in call)
    assert fetch[-3:] == ["--", _GIT_REMOTE, "a" * 40]


@pytest.mark.parametrize(
    "preflight",
    [
        GitCompleted(0, b"https://attacker.invalid/rewrite.git\n", b""),
        GitCompleted(128, f"{_GIT_REMOTE}\n".encode(), b"private error"),
        GitCompleted(0, b"", b""),
        GitCompleted(
            0,
            f"{_GIT_REMOTE}\n{_GIT_REMOTE}\n".encode(),
            b"",
        ),
        GitCompleted(0, _GIT_REMOTE.encode(), b""),
        GitCompleted(0, b"\xff\n", b""),
        GitCompleted(0, b"x" * (64 * 1024 + 1), b""),
    ],
    ids=[
        "mismatch",
        "nonzero",
        "empty",
        "multiple-lines",
        "missing-newline",
        "invalid-utf8",
        "output-overflow",
    ],
)
def test_git_preflight_failure_prevents_fetch_and_is_redacted(
    tmp_path,
    preflight,
):
    calls = []

    def runner(args):
        calls.append(args)
        if "init" in args:
            return GitCompleted(0, b"", b"")
        if "--get-url" in args:
            return preflight
        raise AssertionError("preflight failure must prevent git fetch")

    result = _git_resolver(runner=runner, cache_root=tmp_path).resolve(_git_ref(_sha256(b"x")))

    serialized = str(result.to_json_dict())
    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert not any("fetch" in call for call in calls)
    assert "attacker.invalid" not in serialized
    assert "private error" not in serialized


def test_git_resolver_refuses_oversized_blob(tmp_path):
    resolver = _git_resolver(
        runner=_fake_git_runner(blob=b"x", reported_size=10_000),
        cache_root=tmp_path,
        max_fetch_bytes=1024,
    )

    result = resolver.resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "exceeds" in (result.detail or "")


def test_git_resolver_evicts_cache_over_quota(tmp_path):
    base = tmp_path / "gitcache"
    base.mkdir()
    old = base / "0123456789abcdef"  # named like a per-remote cache the resolver creates
    old.mkdir()
    (old / "objects.pack").write_bytes(b"x" * 5000)
    os.utime(old, (1, 1))  # mark as the least-recently-used cache

    data = b"new pinned code"
    resolver = _git_resolver(
        runner=_fake_git_runner(blob=data),
        cache_root=base,
        max_cache_bytes=1024,  # smaller than the 5000-byte old cache
    )

    result = resolver.resolve(_git_ref(_sha256(data)))

    assert result.status is ResolutionStatus.VERIFIED
    assert not old.exists()  # evicted before the new fetch


def test_registry_from_env_git_denies_remotes_by_default(monkeypatch):
    monkeypatch.delenv("LAB_TRACKER_GIT_ALLOWED_REMOTES", raising=False)

    registry = registry_from_env()
    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, GitResolver)
    )
    result = resolver.resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (result.detail or "")


def test_registry_from_env_git_allowlist_excludes_unlisted_remote(monkeypatch):
    monkeypatch.setenv("LAB_TRACKER_GIT_ALLOWED_REMOTES", "https://other.example/")

    registry = registry_from_env()
    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, GitResolver)
    )
    result = resolver.resolve(_git_ref(_sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "allowlist" in (result.detail or "")


def test_default_registry_preserves_explicit_git_policy_identity():
    policy = _git_policy(_GIT_REMOTE)

    registry = default_registry(git_remote_policy=policy)

    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, GitResolver)
    )
    assert resolver._remote_policy is policy


def test_default_registry_preserves_even_a_falsey_git_policy_identity():
    class FalseyGitPolicy(GitRemotePolicy):
        def __bool__(self):
            return False

    policy = FalseyGitPolicy.from_config(_GIT_REMOTE)

    registry = default_registry(git_remote_policy=policy)

    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, GitResolver)
    )
    assert resolver._remote_policy is policy


def test_registry_from_env_explicit_git_policy_overrides_environment(monkeypatch):
    policy = _git_policy(_GIT_REMOTE)
    monkeypatch.setenv(
        "LAB_TRACKER_GIT_ALLOWED_REMOTES",
        "this environment value is intentionally invalid",
    )

    registry = registry_from_env(
        git_remote_policy=policy,
        http_policy=OutboundHttpPolicy(),
    )

    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, GitResolver)
    )
    assert resolver._remote_policy is policy


def _isolate_real_git_config(monkeypatch, tmp_path):
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir()
    xdg.mkdir()
    for variable in tuple(os.environ):
        if variable.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(variable, raising=False)
    for variable in (
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CEILING_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_WORK_TREE",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", os.fspath(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", os.fspath(xdg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_real_git_preflight_detects_inherited_instead_of_rewrite(
    tmp_path,
    monkeypatch,
):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable")
    _isolate_real_git_config(monkeypatch, tmp_path)
    rewritten = "https://attacker.invalid/private.git"
    subprocess.run(  # noqa: S603 - fixed executable and controlled test values
        [
            git,
            "config",
            "--global",
            f"url.{rewritten}.insteadOf",
            _GIT_REMOTE,
        ],
        check=True,
        capture_output=True,
    )
    calls = []

    def runner(args):
        calls.append(args)
        completed = subprocess.run(  # noqa: S603 - fixed executable, built argv
            [git, *args],
            check=False,
            capture_output=True,
        )
        return GitCompleted(
            completed.returncode,
            completed.stdout,
            completed.stderr,
        )

    result = _git_resolver(runner=runner, cache_root=tmp_path / "cache").resolve(
        _git_ref(_sha256(b"x"))
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.detail == "Git artifact resolution failed."
    assert not any("fetch" in call for call in calls)
    preflight = next(call for call in calls if "--get-url" in call)
    assert preflight[-1] == _GIT_REMOTE


def test_real_git_cli_config_overrides_inherited_exact_redirect_setting(
    tmp_path,
    monkeypatch,
):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable")
    _isolate_real_git_config(monkeypatch, tmp_path)
    exact_key = f"http.{_GIT_REMOTE}.followRedirects"
    subprocess.run(  # noqa: S603 - fixed executable and controlled test values
        [git, "config", "--global", exact_key, "true"],
        check=True,
        capture_output=True,
    )

    generic_only = subprocess.run(  # noqa: S603 - fixed executable and controlled argv
        [
            git,
            "-c",
            "http.followRedirects=false",
            "config",
            "--get-urlmatch",
            "http.followRedirects",
            _GIT_REMOTE,
        ],
        check=True,
        capture_output=True,
    )
    assert generic_only.stdout == b"true\n"

    completed = subprocess.run(  # noqa: S603 - fixed executable and controlled argv
        [
            git,
            "-c",
            "http.followRedirects=false",
            "-c",
            f"{exact_key}=false",
            "config",
            "--get-urlmatch",
            "http.followRedirects",
            _GIT_REMOTE,
        ],
        check=True,
        capture_output=True,
    )

    assert completed.stdout == b"false\n"


def test_git_resolver_rejects_option_like_components(tmp_path):
    runner = _fake_git_runner(blob=b"data")
    resolver = _git_resolver(runner=runner, cache_root=tmp_path)
    # A remote that would be read as a git option must not reach the subprocess.
    ref = ExternalArtifactReference(
        source_system="git",
        uri=f"git+--upload-pack=evil#{'a' * 40}:run.py",
        content_hash=_sha256(b"data"),
    )

    result = resolver.resolve(ref)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "not a git locator" in (result.detail or "")
    assert runner.calls == []
