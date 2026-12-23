"""Common test data and controlled dependencies for artifact resolution."""

import hashlib
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from lab_tracker.artifact_resolution import (
    GitCompleted,
    GitResolver,
    GitStoreResolutionTarget,
    HttpResolver,
    HttpStoreResolutionTarget,
    LocalStoreResolutionTarget,
    RcloneCompleted,
    RcloneStoreResolutionTarget,
    local_store_resolution_target,
    store_relative_reference,
)
from lab_tracker.bounded_subprocess import StdoutConsumer
from lab_tracker.git_remote_policy import (
    GitRemotePolicy,
)
from lab_tracker.local_filesystem_ports import (
    EnumeratedLocalRegularFileTarget,
    LocalRecoveryCandidate,
    LocalRecoveryEnumerationOutcome,
    LocalRecoveryEnumerationResult,
    LocalRecoveryScope,
    LocalRegularFileReadOutcome,
    LocalRegularFileReadResult,
    LocalRegularFileTarget,
    RegisteredLocalRegularFileTarget,
)
from lab_tracker.local_path_policy import LocalPathPolicy
from lab_tracker.local_resolution_budget import (
    LocalResolutionBudget,
)
from lab_tracker.local_store_locator import LocalStoreLocator
from lab_tracker.models import DataStore, ExternalArtifactReference, StoreKind
from lab_tracker.outbound_http import (
    OutboundHttpPolicy,
)
from lab_tracker.rclone_remote_policy import RcloneRemotePolicy
from lab_tracker.store_authority_use import (
    StoreAuthorityUseProof,
)
from tests.support.http import (
    FakeAddressResolver,
    FakeClock,
    FakeHttpResponse,
    FakeSafeHttpClient,
)
from tests.support.store_authority import bound_authority_proof


class _FalseyLocalPathPolicy(LocalPathPolicy):
    __slots__ = ()

    def __bool__(self) -> bool:
        return False


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


_GIT_REMOTE = "https://example.com/org/repo.git"


def _git_policy(*grants: str) -> GitRemotePolicy:
    return GitRemotePolicy.from_config(",".join(grants))


def _git_resolver(*, remote_policy: GitRemotePolicy | None = None, **kwargs):
    return GitResolver(
        remote_policy=remote_policy or _git_policy(_GIT_REMOTE),
        **kwargs,
    )


def _rclone_policy(*grants: str) -> RcloneRemotePolicy:
    return RcloneRemotePolicy.from_config(",".join(grants))


_LocalReadCallback = Callable[
    [LocalRegularFileTarget, LocalResolutionBudget, StdoutConsumer],
    LocalRegularFileReadResult,
]


class _CallbackLocalFileReader:
    """Small port fake that leaves budget accounting visible to each test."""

    def __init__(self, callback: _LocalReadCallback) -> None:
        self._callback = callback
        self.calls: list[LocalRegularFileTarget] = []

    def read_regular_file(
        self,
        target: LocalRegularFileTarget,
        *,
        budget: LocalResolutionBudget,
        stdout_consumer: StdoutConsumer,
    ) -> LocalRegularFileReadResult:
        self.calls.append(target)
        return self._callback(target, budget, stdout_consumer)


class _StaticLocalRecoveryEnumerator:
    def __init__(self, result: LocalRecoveryEnumerationResult) -> None:
        self.result = result
        self.calls: list[dict[str, object]] = []

    def enumerate_recovery_candidates(
        self,
        scope: LocalRecoveryScope,
        *,
        target_name: str | None,
        max_files: int,
        max_directories: int,
        budget: LocalResolutionBudget,
    ) -> LocalRecoveryEnumerationResult:
        self.calls.append(
            {
                "scope": scope,
                "target_name": target_name,
                "max_files": max_files,
                "max_directories": max_directories,
                "budget": budget,
                "deadline": budget.deadline,
            }
        )
        return self.result


def _registered_recovery_result(
    store_root: str,
    *locators: tuple[str, ...],
    outcome: LocalRecoveryEnumerationOutcome = LocalRecoveryEnumerationOutcome.COMPLETE,
    directories: int = 1,
) -> LocalRecoveryEnumerationResult:
    return LocalRecoveryEnumerationResult(
        outcome,
        tuple(
            LocalRecoveryCandidate(
                RegisteredLocalRegularFileTarget(store_root, locator),
                locator[-1],
            )
            for locator in locators
        ),
        directories,
    )


def _direct_recovery_result(
    *locators: tuple[str, ...],
    outcome: LocalRecoveryEnumerationOutcome = LocalRecoveryEnumerationOutcome.COMPLETE,
    directories: int = 1,
) -> LocalRecoveryEnumerationResult:
    return LocalRecoveryEnumerationResult(
        outcome,
        tuple(
            LocalRecoveryCandidate(
                EnumeratedLocalRegularFileTarget(0, locator),
                locator[-1],
            )
            for locator in locators
        ),
        directories,
    )


def _complete_local_read(
    data: bytes,
    budget: LocalResolutionBudget,
    stdout_consumer: StdoutConsumer,
    *,
    chunks: tuple[bytes, ...] | None = None,
) -> LocalRegularFileReadResult:
    streamed = chunks if chunks is not None else (data,)
    assert b"".join(streamed) == data
    with budget.reserve() as reservation:
        assert len(data) <= reservation.allowance_bytes
        for chunk in streamed:
            stdout_consumer(chunk)
        reservation.settle_clean(payload_bytes=len(data))
    return LocalRegularFileReadResult(
        LocalRegularFileReadOutcome.COMPLETE,
        len(data),
    )


def _clean_local_read(
    outcome: LocalRegularFileReadOutcome,
    budget: LocalResolutionBudget,
) -> LocalRegularFileReadResult:
    assert outcome in {
        LocalRegularFileReadOutcome.MISSING,
        LocalRegularFileReadOutcome.DENIED,
    }
    with budget.reserve() as reservation:
        reservation.release_clean_zero(stdout_bytes=0)
    return LocalRegularFileReadResult(outcome, 0)


def _terminal_local_read(
    budget: LocalResolutionBudget,
    stdout_consumer: StdoutConsumer,
    *,
    partial: bytes = b"",
) -> LocalRegularFileReadResult:
    with budget.reserve() as reservation:
        assert len(partial) <= reservation.allowance_bytes
        if partial:
            stdout_consumer(partial)
        reservation.consume_terminal()
    return LocalRegularFileReadResult(LocalRegularFileReadOutcome.FAILED, 0)


class _FakeProcessExecutor:
    """Deterministic executor seam that still exercises streaming consumers."""

    def __init__(self, steps, *, on_run=None):
        self.steps = list(steps)
        self.on_run = on_run
        self.calls = []

    def run(
        self,
        command,
        *,
        deadline,
        stdout_limit_bytes,
        stderr_limit_bytes,
        stdout_consumer=None,
        cwd=None,
        env=None,
    ):
        deadline.check()
        index = len(self.calls)
        self.calls.append(
            {
                "command": list(command),
                "deadline": deadline,
                "stdout_limit_bytes": stdout_limit_bytes,
                "stderr_limit_bytes": stderr_limit_bytes,
                "streaming": stdout_consumer is not None,
                "cwd": cwd,
                "env": env,
            }
        )
        if self.on_run is not None:
            self.on_run(index, deadline)
        deadline.check()
        if "ls-remote" in command and "--get-url" in command:
            remote = command[-1]
            stdout = f"{remote}\n".encode()
            assert len(stdout) <= stdout_limit_bytes
            return SimpleNamespace(
                returncode=0,
                stdout=stdout,
                stdout_bytes=len(stdout),
                stderr_bytes=0,
            )
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        returncode, chunks, stderr = step
        stdout = b"".join(chunks)
        assert len(stderr) <= stderr_limit_bytes
        if stdout_consumer is None:
            assert len(stdout) <= stdout_limit_bytes
        else:
            for chunk in chunks:
                deadline.check()
                stdout_consumer(chunk)
                deadline.check()
            stdout = b""
        return SimpleNamespace(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )


def _forbid_real_processes(monkeypatch):
    """Never contact real remotes if the registry drops the supplied executor."""

    def unexpected_process(*_args, **_kwargs):
        raise AssertionError("resolution tried to start a real subprocess")

    monkeypatch.setattr(subprocess, "Popen", unexpected_process)


class _FalseyProcessExecutor(_FakeProcessExecutor):
    def __bool__(self):
        return False


def _local_ref(
    path: Path, content_hash: str, *, source_system: str = "local"
) -> ExternalArtifactReference:
    return ExternalArtifactReference(
        source_system=source_system,
        uri=path.as_uri(),
        content_hash=content_hash,
    )


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    target = tmp_path / name
    target.write_bytes(data)
    return target


_PUBLIC_HTTP_IP = "93.184.216.34"


def _registered_http_target(
    *,
    base: str = "https://store.example/base",
    locator: str = "nested/artifact.bin",
    content_hash: str | None = None,
    name: str = "web",
) -> HttpStoreResolutionTarget:
    target = store_relative_reference(
        bound_authority_proof(name=name, kind=StoreKind.HTTP, root=base),
        path=locator,
        content_hash=content_hash or _sha256(b"artifact"),
    )
    assert isinstance(target, HttpStoreResolutionTarget)
    return target


def _safe_http_resolver(
    *outcomes: FakeHttpResponse | BaseException,
    dns: FakeAddressResolver | None = None,
    clock: FakeClock | None = None,
    deadline_seconds: float = 30.0,
    max_fetch_bytes: int = 64 * 1024 * 1024,
    max_redirects: int = 3,
) -> tuple[HttpResolver, FakeSafeHttpClient, FakeAddressResolver]:
    address_resolver = dns or FakeAddressResolver({"store.example": [_PUBLIC_HTTP_IP]})
    client = FakeSafeHttpClient(outcomes)
    resolver = HttpResolver(
        policy=OutboundHttpPolicy(address_resolver=address_resolver),
        client=client,
        deadline_seconds=deadline_seconds,
        clock=clock or FakeClock(),
        max_fetch_bytes=max_fetch_bytes,
        max_redirects=max_redirects,
    )
    return resolver, client, address_resolver


def _fake_rclone_runner(*, size_bytes: int | None, body: bytes, cat_returncode: int = 0):
    calls: list[list[str]] = []

    def runner(args):
        calls.append(args)
        if args[0] == "size":
            if size_bytes is None:
                return RcloneCompleted(1, b"", b"directory not found")
            return RcloneCompleted(
                0, f'{{"count":1,"bytes":{size_bytes},"sizeless":0}}'.encode(), b""
            )
        if args[0] == "cat":
            return RcloneCompleted(cat_returncode, body, b"" if cat_returncode == 0 else b"boom")
        raise AssertionError(f"unexpected rclone args: {args}")

    runner.calls = calls
    return runner


def _data_store(kind: StoreKind, root: str, **overrides) -> DataStore:
    fields = {
        "store_id": uuid4(),
        "project_id": uuid4(),
        "name": "store",
        "kind": kind,
        "root": root,
    }
    fields.update(overrides)
    return DataStore(**fields)


def _store_proof(kind: StoreKind, root: str, **overrides) -> StoreAuthorityUseProof:
    """Mint the use-time proof a registered store of this shape would carry."""

    fields: dict[str, object] = {"name": "store", "kind": kind, "root": root}
    fields.update(overrides)
    return bound_authority_proof(**fields)


def _rclone_store_target(
    *,
    root: str = "experiments",
    remote: str | None = "lab-onedrive",
    locator_path: str = "001/x.fcs",
    content_hash: str | None = None,
) -> RcloneStoreResolutionTarget:
    proof = _store_proof(
        StoreKind.ONEDRIVE,
        root,
        name="lab",
        credential_ref=remote,
    )
    target = store_relative_reference(
        proof,
        path=locator_path,
        content_hash=content_hash or _sha256(b"x"),
    )
    assert isinstance(target, RcloneStoreResolutionTarget)
    return target


def _git_store_target(
    *,
    remote: str = _GIT_REMOTE,
    repository_path: str = "analysis/run.py",
    object_id: str = "a" * 40,
    content_hash: str | None = None,
    name: str = "repo",
) -> GitStoreResolutionTarget:
    proof = _store_proof(StoreKind.GIT, remote, name=name)
    target = store_relative_reference(
        proof,
        path=f"{repository_path}@{object_id}",
        content_hash=content_hash or _sha256(b"artifact"),
    )
    assert isinstance(target, GitStoreResolutionTarget)
    return target


def _local_store_target(
    proof: StoreAuthorityUseProof,
    locator_path: str,
    content_hash: str,
) -> LocalStoreResolutionTarget:
    locator = LocalStoreLocator.parse_decoded(locator_path)
    assert locator is not None
    logical_reference = ExternalArtifactReference.for_local_store(
        store_name=proof.definition.name,
        locator=locator.path,
        content_hash=content_hash,
    )
    target = local_store_resolution_target(
        proof,
        locator=locator,
        logical_reference=logical_reference,
    )
    assert isinstance(target, LocalStoreResolutionTarget)
    return target


def _fake_git_runner(
    *,
    blob: bytes | None,
    fetch_returncode: int = 0,
    cat_returncode: int = 0,
    size_returncode: int = 0,
    reported_size: int | None = None,
):
    calls: list[list[str]] = []

    def runner(args):
        calls.append(args)
        command = next(
            candidate
            for candidate in ("init", "ls-remote", "fetch", "cat-file")
            if candidate in args
        )
        command_index = args.index(command)
        if command == "init":
            return GitCompleted(0, b"", b"")
        if command == "ls-remote":
            assert args[command_index + 1 : command_index + 3] == [
                "--get-url",
                "--",
            ]
            remote = args[command_index + 3]
            return GitCompleted(0, f"{remote}\n".encode(), b"")
        if command == "fetch":
            return GitCompleted(
                fetch_returncode,
                b"",
                b"" if fetch_returncode == 0 else b"remote error: not found",
            )
        if command == "cat-file":
            mode = args[command_index + 1] if len(args) > command_index + 1 else ""
            if mode == "-s":
                if size_returncode != 0:
                    return GitCompleted(size_returncode, b"", b"fatal: bad object")
                size = reported_size if reported_size is not None else len(blob or b"")
                return GitCompleted(0, f"{size}\n".encode(), b"")
            if cat_returncode != 0:
                return GitCompleted(cat_returncode, b"", b"fatal: bad object")
            return GitCompleted(0, blob or b"", b"")
        raise AssertionError(f"unexpected git args: {args}")

    runner.calls = calls
    return runner
