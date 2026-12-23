from typing import cast

import pytest

import lab_tracker.artifact_resolution as artifact_resolution
from lab_tracker.artifact_resolution import (
    GitStoreResolutionTarget,
    HttpStoreResolutionTarget,
    LocalFilesystemResolver,
    LocalStoreResolutionTarget,
    RcloneStoreResolutionTarget,
    ResolutionStatus,
    ResolverRegistry,
    git_store_resolution_target,
    http_store_resolution_target,
    is_verifiable_hash,
    local_store_resolution_target,
    parse_content_hash,
    rclone_store_resolution_target,
    store_relative_reference,
)
from lab_tracker.data_store_definition import (
    DataStoreDefinitionError,
    DataStoreDefinitionErrorCode,
    ValidatedDataStoreDefinition,
)
from lab_tracker.git_remote_policy import (
    parse_git_remote_address,
)
from lab_tracker.git_store_locator import PinnedGitPath
from lab_tracker.local_store_locator import LocalStoreLocator, PortableStorePath
from lab_tracker.models import ExternalArtifactReference, StoreKind
from lab_tracker.outbound_http import (
    RegisteredHttpPrefix,
)
from lab_tracker.rclone_store_locator import RcloneRemoteName, RegisteredRcloneRoot
from lab_tracker.store_authority_use import (
    StoreAuthorityBindingIdentity,
    StoreAuthorityUseProof,
)
from tests.artifacts.resolution.helpers import (
    _GIT_REMOTE,
    _data_store,
    _fake_git_runner,
    _git_resolver,
    _local_ref,
    _rclone_store_target,
    _sha256,
    _store_proof,
    _write,
)
from tests.support.store_authority import sealed_binding_identity


def test_parse_content_hash_with_prefix():
    assert parse_content_hash("sha256:ABCdef") == ("sha256", "abcdef")


def test_parse_content_hash_bare_hex_assumes_sha256():
    assert parse_content_hash("abcDEF") == ("sha256", "abcdef")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sha256:abc", True),
        ("md5:abc", True),
        ("abc", True),  # bare hex -> sha256
        ("datalad-key:xyz", False),
        ("sha256:", False),
    ],
)
def test_is_verifiable_hash(value, expected):
    assert is_verifiable_hash(value) is expected


def test_external_artifact_reference_for_store_rejects_leading_slash():
    with pytest.raises(ValueError, match="Invalid local-store"):
        ExternalArtifactReference.for_local_store(
            store_name="lab-onedrive",
            locator="/exp/001/x.fcs",
            content_hash=_sha256(b"x"),
        )


def test_external_artifact_reference_for_store_sets_canonical_fields_and_uri():
    ref = ExternalArtifactReference.for_local_store(
        store_name="lab-onedrive",
        locator="exp/001/x.fcs",
        content_hash=_sha256(b"x"),
    )

    assert ref.store_name == "lab-onedrive"
    assert ref.locator == "exp/001/x.fcs"
    assert ref.uri == "store://lab-onedrive/exp/001/x.fcs"
    assert ref.source_system == "store"


def test_external_artifact_reference_rejects_unpaired_store_fields():
    with pytest.raises(ValueError, match="together"):
        ExternalArtifactReference(
            source_system="store",
            uri="store://lab/x",
            content_hash=_sha256(b"x"),
            store_name="lab",
        )


def test_external_artifact_reference_without_store_fields_is_valid():
    ref = ExternalArtifactReference(
        source_system="s3", uri="s3://bucket/key", content_hash=_sha256(b"x")
    )
    assert ref.store_name is None
    assert ref.locator is None


def test_no_store_target_can_be_built_from_a_row_without_a_use_time_proof(tmp_path):
    # A registered row on its own used to be enough to mint a dispatchable
    # target.  Every factory now demands a use-time proof, so "an authorized
    # remote target that was never authorized" is not a representable state.
    store = _data_store(StoreKind.LOCAL_FS, str(tmp_path))
    row = cast(StoreAuthorityUseProof, store)
    local_locator = LocalStoreLocator.parse_decoded("artifact.bin")
    portable_locator = PortableStorePath.parse_decoded("artifact.bin")
    pin = PinnedGitPath.parse_decoded(f"analysis/run.py@{'a' * 40}")
    assert local_locator is not None
    assert portable_locator is not None
    assert pin is not None
    reference = ExternalArtifactReference.for_local_store(
        store_name=store.name,
        locator=local_locator.path,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(ValueError, match="use-time authority proof"):
        store_relative_reference(row, path="artifact.bin", content_hash=_sha256(b"x"))
    with pytest.raises(ValueError, match="use-time authority proof"):
        local_store_resolution_target(
            row,
            locator=local_locator,
            logical_reference=reference,
        )
    with pytest.raises(ValueError, match="use-time authority proof"):
        http_store_resolution_target(
            row,
            locator=portable_locator,
            logical_reference=reference,
        )
    with pytest.raises(ValueError, match="use-time authority proof"):
        rclone_store_resolution_target(
            row,
            locator=portable_locator,
            logical_reference=reference,
        )
    with pytest.raises(ValueError, match="use-time authority proof"):
        git_store_resolution_target(row, pin=pin, logical_reference=reference)


def test_store_relative_reference_local_builds_scoped_logical_target(tmp_path):
    root = tmp_path / "data store"
    proof = _store_proof(StoreKind.LOCAL_FS, str(root))
    target = store_relative_reference(
        proof,
        path="exp/001/x.txt",
        content_hash=_sha256(b"x"),
    )

    assert isinstance(target, LocalStoreResolutionTarget)
    assert target.store_root == str(root)
    assert target.locator.components == ("exp", "001", "x.txt")
    assert target.logical_reference.source_system == "store"
    assert target.logical_reference.uri == "store://store/exp/001/x.txt"


def test_local_store_target_factory_rejects_mismatched_logical_identity(tmp_path):
    proof = _store_proof(StoreKind.LOCAL_FS, str(tmp_path), name="lab-fs")
    locator = LocalStoreLocator.parse_decoded("nested/artifact.bin")
    other_locator = LocalStoreLocator.parse_decoded("other/artifact.bin")
    assert locator is not None
    assert other_locator is not None
    reference = ExternalArtifactReference.for_local_store(
        store_name=proof.definition.name,
        locator=locator.path,
        content_hash=_sha256(b"x"),
    )
    wrong_store_reference = reference.model_copy(
        update={"store_name": "other", "uri": "store://other/nested/artifact.bin"}
    )
    wrong_uri_reference = reference.model_copy(update={"uri": "store://lab-fs/other/artifact.bin"})

    assert (
        local_store_resolution_target(
            proof,
            locator=locator,
            logical_reference=wrong_store_reference,
        )
        is None
    )
    assert (
        local_store_resolution_target(
            proof,
            locator=other_locator,
            logical_reference=reference,
        )
        is None
    )
    assert (
        local_store_resolution_target(
            proof,
            locator=locator,
            logical_reference=wrong_uri_reference,
        )
        is None
    )


def test_local_store_target_cannot_be_constructed_without_validated_factory(
    tmp_path,
):
    locator = LocalStoreLocator.parse_decoded("artifact.bin")
    assert locator is not None
    reference = ExternalArtifactReference.for_local_store(
        store_name="lab-fs",
        locator=locator.path,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(TypeError, match="validated factory"):
        LocalStoreResolutionTarget(
            logical_reference=reference,
            store_root=str(tmp_path),
            locator=locator,
            authority_binding_identity=sealed_binding_identity(),
            _factory_token=object(),
        )


def test_local_store_target_cannot_be_constructed_without_sealed_authority(tmp_path):
    locator = LocalStoreLocator.parse_decoded("artifact.bin")
    assert locator is not None
    reference = ExternalArtifactReference.for_local_store(
        store_name="lab-fs",
        locator=locator.path,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(ValueError, match="sealed authority identity"):
        LocalStoreResolutionTarget(
            logical_reference=reference,
            store_root=str(tmp_path),
            locator=locator,
            authority_binding_identity=cast(StoreAuthorityBindingIdentity, None),
            _factory_token=artifact_resolution._LOCAL_STORE_TARGET_FACTORY_TOKEN,
        )


def test_local_store_materialization_does_no_host_path_io_for_escaping_locator(
    tmp_path, monkeypatch
):
    proof = _store_proof(StoreKind.LOCAL_FS, str(tmp_path / "store"))

    def unexpected_host_path_operation(*_args, **_kwargs):
        raise AssertionError("invalid local materialization touched a host path")

    monkeypatch.setattr(
        artifact_resolution.Path,
        "as_uri",
        unexpected_host_path_operation,
    )
    monkeypatch.setattr(
        artifact_resolution.os.path,
        "realpath",
        unexpected_host_path_operation,
    )
    monkeypatch.setattr(
        artifact_resolution.os,
        "open",
        unexpected_host_path_operation,
    )

    assert (
        store_relative_reference(
            proof,
            path="../sibling-secret.txt",
            content_hash=_sha256(b"x"),
        )
        is None
    )


def test_relative_local_store_root_can_never_reach_a_use_time_proof(monkeypatch):
    # The old permissive path let a relative root reach store_relative_reference
    # and be rejected there.  A target now requires a use-time proof, and no
    # proof can exist for a root the definition validator refuses.  The refusal
    # must still cost no host-path I/O, exactly as the old rejection did.
    def unexpected_host_path_operation(*_args, **_kwargs):
        raise AssertionError("rejecting a relative local root touched a host path")

    monkeypatch.setattr(
        artifact_resolution.Path,
        "as_uri",
        unexpected_host_path_operation,
    )
    monkeypatch.setattr(
        artifact_resolution.os.path,
        "realpath",
        unexpected_host_path_operation,
    )
    monkeypatch.setattr(
        artifact_resolution.os,
        "open",
        unexpected_host_path_operation,
    )

    with pytest.raises(DataStoreDefinitionError) as excinfo:
        _store_proof(StoreKind.LOCAL_FS, "relative/store")

    assert excinfo.value.code is DataStoreDefinitionErrorCode.INVALID_ROOT


def test_broader_global_root_does_not_make_sibling_escape_a_store_locator(tmp_path):
    store_root = tmp_path / "store"
    store_root.mkdir()
    sibling = _write(tmp_path, "sibling-secret.txt", b"secret")
    proof = _store_proof(StoreKind.LOCAL_FS, str(store_root))
    resolver = LocalFilesystemResolver(allowed_roots=[tmp_path])

    target = store_relative_reference(
        proof,
        path="../sibling-secret.txt",
        content_hash=_sha256(b"secret"),
    )
    ordinary = resolver.resolve(_local_ref(sibling, _sha256(b"secret")))

    assert target is None
    assert ordinary.status is ResolutionStatus.VERIFIED


def test_store_relative_reference_rclone_uses_credential_ref_as_remote():
    proof = _store_proof(
        StoreKind.ONEDRIVE, "experiments", name="lab", credential_ref="lab-onedrive"
    )
    target = store_relative_reference(
        proof,
        path="001/x.fcs",
        content_hash=_sha256(b"x"),
    )

    assert isinstance(target, RcloneStoreResolutionTarget)
    assert target.remote.value == "lab-onedrive"
    assert target.registered_root.rooted is False
    assert target.registered_root.components == ("experiments",)
    assert target.locator.components == ("001", "x.fcs")
    assert target.argv_target == "lab-onedrive:experiments/001/x.fcs"
    assert target.logical_reference.source_system == "store"
    assert target.logical_reference.uri == "store://lab/001/x.fcs"


@pytest.mark.parametrize(
    ("root", "expected"),
    (
        ("experiments", "lab-onedrive:experiments/001/x.fcs"),
        ("/experiments", "lab-onedrive:/experiments/001/x.fcs"),
        ("/", "lab-onedrive:/001/x.fcs"),
    ),
)
def test_rclone_store_target_preserves_registered_root_mode(root, expected):
    target = _rclone_store_target(root=root)

    assert target.argv_target == expected


def test_rclone_store_target_uses_name_only_when_credential_ref_is_absent():
    fallback = _rclone_store_target(remote=None)

    assert fallback.remote.value == "lab"
    assert fallback.argv_target == "lab:experiments/001/x.fcs"


def test_empty_rclone_credential_ref_can_never_reach_a_use_time_proof(monkeypatch):
    # An empty credential reference used to reach store_relative_reference and
    # be rejected there.  It can no longer mint the proof a target requires, and
    # the refusal must still cost no host I/O.  A dispatched rclone process is
    # unreachable by construction: no executor exists without a target.
    def unexpected_host_operation(*_args, **_kwargs):
        raise AssertionError("rejecting an empty rclone credential touched the host")

    monkeypatch.setattr(artifact_resolution.os, "open", unexpected_host_operation)
    monkeypatch.setattr(artifact_resolution.os, "makedirs", unexpected_host_operation)

    with pytest.raises(DataStoreDefinitionError) as excinfo:
        _store_proof(
            StoreKind.ONEDRIVE,
            "experiments",
            name="lab",
            credential_ref="",
        )

    assert excinfo.value.code is DataStoreDefinitionErrorCode.INVALID_CREDENTIAL_REF


def test_rclone_store_target_factory_rejects_mismatched_logical_identity():
    proof = _store_proof(
        StoreKind.ONEDRIVE,
        "experiments",
        name="lab",
        credential_ref="lab-onedrive",
    )
    locator = PortableStorePath.parse_decoded("001/x.fcs")
    assert locator is not None
    reference = ExternalArtifactReference(
        source_system="store",
        uri="store://other/001/x.fcs",
        content_hash=_sha256(b"x"),
        store_name="other",
        locator=locator.path,
    )

    assert (
        rclone_store_resolution_target(
            proof,
            locator=locator,
            logical_reference=reference,
        )
        is None
    )


def test_rclone_store_target_cannot_bypass_validated_factory():
    locator = PortableStorePath.parse_decoded("001/x.fcs")
    remote = RcloneRemoteName.parse("lab-onedrive")
    root = RegisteredRcloneRoot.parse_decoded("experiments")
    assert locator is not None
    assert remote is not None
    assert root is not None
    reference = ExternalArtifactReference(
        source_system="store",
        uri="store://lab/001/x.fcs",
        content_hash=_sha256(b"x"),
        store_name="lab",
        locator=locator.path,
    )

    with pytest.raises(TypeError, match="validated factory"):
        RcloneStoreResolutionTarget(
            logical_reference=reference,
            remote=remote,
            registered_root=root,
            locator=locator,
            authority_binding_identity=sealed_binding_identity(),
            _factory_token=object(),
        )


def test_rclone_store_target_cannot_be_constructed_without_sealed_authority():
    locator = PortableStorePath.parse_decoded("001/x.fcs")
    remote = RcloneRemoteName.parse("lab-onedrive")
    root = RegisteredRcloneRoot.parse_decoded("experiments")
    assert locator is not None
    assert remote is not None
    assert root is not None
    reference = ExternalArtifactReference(
        source_system="store",
        uri="store://lab/001/x.fcs",
        content_hash=_sha256(b"x"),
        store_name="lab",
        locator=locator.path,
    )

    with pytest.raises(ValueError, match="sealed authority identity"):
        RcloneStoreResolutionTarget(
            logical_reference=reference,
            remote=remote,
            registered_root=root,
            locator=locator,
            authority_binding_identity=cast(StoreAuthorityBindingIdentity, None),
            _factory_token=artifact_resolution._RCLONE_STORE_TARGET_FACTORY_TOKEN,
        )


def test_store_relative_reference_http_builds_scoped_logical_target():
    proof = _store_proof(StoreKind.HTTP, "https://files.example/base", name="web")
    target = store_relative_reference(
        proof,
        path="nested/x.bin",
        content_hash=_sha256(b"x"),
    )

    assert isinstance(target, HttpStoreResolutionTarget)
    assert target.locator.components == ("nested", "x.bin")
    assert target.registered_prefix.canonical_url == "https://files.example/base/"
    assert target.logical_reference.source_system == "store"
    assert target.logical_reference.uri == "store://web/nested/x.bin"
    assert target.logical_reference.store_name == "web"
    assert target.logical_reference.locator == "nested/x.bin"


def test_http_store_target_prefix_comes_from_the_proof_and_never_a_row_endpoint():
    # A row endpoint used to take precedence over the registered root.  A
    # use-time proof carries a validated definition that can never hold an
    # endpoint, so the prefix is always the canonical authorized root.
    proof = _store_proof(StoreKind.HTTP, "https://files.example/base", name="web")
    target = store_relative_reference(
        proof,
        path="x.bin",
        content_hash=_sha256(b"x"),
    )

    assert proof.definition.endpoint is None
    assert isinstance(target, HttpStoreResolutionTarget)
    assert target.registered_prefix.canonical_url == "https://files.example/base/"

    with pytest.raises(DataStoreDefinitionError) as excinfo:
        ValidatedDataStoreDefinition.create(
            name="web",
            kind=StoreKind.HTTP,
            root="https://root.example/ignored",
            endpoint="https://files.example/base",
        )

    assert excinfo.value.code is DataStoreDefinitionErrorCode.ENDPOINT_NOT_ALLOWED


def test_http_store_target_factory_rejects_mismatched_logical_identity():
    proof = _store_proof(
        StoreKind.HTTP,
        "https://files.example/base",
        name="web",
    )
    locator = PortableStorePath.parse_decoded("nested/x.bin")
    assert locator is not None
    reference = ExternalArtifactReference.for_store(
        store_name="web",
        locator=locator.path,
        content_hash=_sha256(b"x"),
    )

    assert (
        http_store_resolution_target(
            proof,
            locator=locator,
            logical_reference=reference.model_copy(
                update={
                    "store_name": "other",
                    "uri": "store://other/nested/x.bin",
                }
            ),
        )
        is None
    )
    assert (
        http_store_resolution_target(
            proof,
            locator=PortableStorePath(("other.bin",)),
            logical_reference=reference,
        )
        is None
    )
    assert (
        http_store_resolution_target(
            proof,
            locator=locator,
            logical_reference=reference.model_copy(update={"uri": "store://web/other.bin"}),
        )
        is None
    )


def test_http_store_target_cannot_be_constructed_without_validated_factory():
    locator = PortableStorePath(("artifact.bin",))
    prefix = RegisteredHttpPrefix.parse("https://files.example/base")
    assert prefix is not None
    reference = ExternalArtifactReference.for_store(
        store_name="web",
        locator=locator.path,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(TypeError, match="validated factory"):
        HttpStoreResolutionTarget(
            logical_reference=reference,
            registered_prefix=prefix,
            locator=locator,
            authority_binding_identity=sealed_binding_identity(),
            _factory_token=object(),
        )


def test_http_store_target_cannot_be_constructed_without_sealed_authority():
    locator = PortableStorePath(("artifact.bin",))
    prefix = RegisteredHttpPrefix.parse("https://files.example/base")
    assert prefix is not None
    reference = ExternalArtifactReference.for_store(
        store_name="web",
        locator=locator.path,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(ValueError, match="sealed authority identity"):
        HttpStoreResolutionTarget(
            logical_reference=reference,
            registered_prefix=prefix,
            locator=locator,
            authority_binding_identity=cast(StoreAuthorityBindingIdentity, None),
            _factory_token=artifact_resolution._HTTP_STORE_TARGET_FACTORY_TOKEN,
        )


@pytest.mark.parametrize(
    "locator",
    (
        "../secret.bin",
        "nested/%2e%2e/secret.bin",
        "nested\\secret.bin",
    ),
)
def test_invalid_http_store_materialization_returns_none_without_network_io(
    locator: str,
    monkeypatch,
):
    proof = _store_proof(StoreKind.HTTP, "https://files.example/base", name="web")

    def unexpected_network_operation(*_args, **_kwargs):
        raise AssertionError("invalid HTTP store materialization performed network I/O")

    monkeypatch.setattr(
        artifact_resolution.OutboundHttpPolicy,
        "authorize",
        unexpected_network_operation,
    )

    assert (
        store_relative_reference(
            proof,
            path=locator,
            content_hash=_sha256(b"x"),
        )
        is None
    )


@pytest.mark.parametrize(
    "base",
    (
        "https://files.example/base?token=secret",
        "https://user:secret@files.example/base",
    ),
)
def test_unsafe_http_store_base_can_never_reach_a_use_time_proof(
    base: str,
    monkeypatch,
):
    # A query string or embedded credentials used to reach
    # store_relative_reference and be rejected there.  Such a base can no
    # longer mint the proof a target requires, and the refusal must still cost
    # no network I/O.
    def unexpected_network_operation(*_args, **_kwargs):
        raise AssertionError("rejecting an unsafe HTTP base performed network I/O")

    monkeypatch.setattr(
        artifact_resolution.OutboundHttpPolicy,
        "authorize",
        unexpected_network_operation,
    )

    with pytest.raises(DataStoreDefinitionError) as excinfo:
        _store_proof(StoreKind.HTTP, base, name="web")

    assert excinfo.value.code is DataStoreDefinitionErrorCode.INVALID_ROOT


def test_unsupported_store_kind_can_never_reach_a_use_time_proof():
    # store_relative_reference used to be handed any registered row and fall
    # through to None for an unsupported adapter.  Every kind a definition can
    # validate is now one of the four adapter kinds, so the fall-through is not
    # reachable: an unsupported kind cannot mint a proof at all.
    with pytest.raises(DataStoreDefinitionError) as excinfo:
        _store_proof(StoreKind.DATABASE, "postgresql://lims", name="lims")

    assert excinfo.value.code is DataStoreDefinitionErrorCode.UNSUPPORTED_KIND


def test_store_relative_reference_git_builds_scoped_logical_target():
    proof = _store_proof(StoreKind.GIT, "https://example.com/org/repo.git", name="repo")
    commit = "a" * 40
    target = store_relative_reference(
        proof, path=f"analysis/run.py@{commit}", content_hash=_sha256(b"x")
    )

    assert isinstance(target, GitStoreResolutionTarget)
    assert target.remote.subprocess_value == _GIT_REMOTE
    assert target.pin.path.components == ("analysis", "run.py")
    assert target.pin.object_id.value == commit
    assert target.pin.object_id.object_format == "sha1"
    assert target.logical_reference.source_system == "store"
    assert target.logical_reference.store_name == "repo"
    assert target.logical_reference.locator == f"analysis/run.py@{commit}"
    assert target.logical_reference.uri == f"store://repo/analysis/run.py@{commit}"


def test_store_relative_reference_git_retains_internal_at_and_sha256_pin():
    object_id = "b" * 64

    target = store_relative_reference(
        _store_proof(StoreKind.GIT, _GIT_REMOTE, name="repo"),
        path=f"analysis/model@v2.py@{object_id}",
        content_hash=_sha256(b"x"),
    )

    assert isinstance(target, GitStoreResolutionTarget)
    assert target.pin.path.path == "analysis/model@v2.py"
    assert target.pin.object_id.value == object_id
    assert target.pin.object_id.object_format == "sha256"
    assert target.logical_reference.uri == (f"store://repo/analysis/model@v2.py@{object_id}")


def test_store_relative_reference_git_without_commit_returns_none():
    proof = _store_proof(StoreKind.GIT, "https://example.com/org/repo.git", name="repo")
    assert (
        store_relative_reference(proof, path="analysis/run.py", content_hash=_sha256(b"x")) is None
    )


@pytest.mark.parametrize(
    "locator",
    (
        "analysis/run.py@HEAD",
        f"analysis/run.py@{'A' * 40}",
        f"analysis/run.py@{'0' * 40}",
        "analysis/run.py@abcdef1",
        f"/analysis/run.py@{'a' * 40}",
        f"analysis/../secret.py@{'a' * 40}",
        f"analysis/run:1.py@{'a' * 40}",
        f"analysis\\run.py@{'a' * 40}",
        f"analysis/%72un.py@{'a' * 40}",
    ),
    ids=(
        "symbolic-ref",
        "uppercase-object-id",
        "zero-object-id",
        "abbreviated-object-id",
        "absolute-path",
        "traversal",
        "windows-ads",
        "backslash",
        "encoded-path-alias",
    ),
)
def test_store_relative_reference_rejects_invalid_git_target_without_host_io(
    locator,
    monkeypatch,
):
    def unexpected_cache_creation(*_args, **_kwargs):
        raise AssertionError("invalid registered Git target touched the cache")

    monkeypatch.setattr(artifact_resolution.os, "makedirs", unexpected_cache_creation)

    target = store_relative_reference(
        _store_proof(StoreKind.GIT, _GIT_REMOTE, name="repo"),
        path=locator,
        content_hash=_sha256(b"x"),
    )

    assert target is None


@pytest.mark.parametrize(
    "root",
    ("https://user:secret@example.com/repo.git", "../local-repo.git"),
    ids=("credentialed-remote", "local-remote"),
)
def test_unsafe_git_remote_can_never_reach_a_use_time_proof(root: str, monkeypatch):
    # A credentialed or local remote used to reach store_relative_reference and
    # be rejected there.  It can no longer mint the proof a target requires, and
    # the refusal must still create no working or cache directory.
    def unexpected_cache_creation(*_args, **_kwargs):
        raise AssertionError("rejecting an unsafe Git remote created a directory")

    monkeypatch.setattr(artifact_resolution.os, "makedirs", unexpected_cache_creation)

    with pytest.raises(DataStoreDefinitionError) as excinfo:
        _store_proof(StoreKind.GIT, root, name="repo")

    assert excinfo.value.code is DataStoreDefinitionErrorCode.INVALID_ROOT


def test_git_store_target_factory_rejects_mismatched_logical_identity():
    proof = _store_proof(StoreKind.GIT, _GIT_REMOTE, name="repo")
    pin = PinnedGitPath.parse_decoded(f"analysis/run.py@{'a' * 40}")
    other_pin = PinnedGitPath.parse_decoded(f"analysis/other.py@{'a' * 40}")
    assert pin is not None
    assert other_pin is not None
    reference = ExternalArtifactReference.for_git_store(
        store_name=proof.definition.name,
        repository_path=pin.path.path,
        object_id=pin.object_id.value,
        content_hash=_sha256(b"x"),
    )

    assert (
        git_store_resolution_target(
            proof,
            pin=pin,
            logical_reference=reference.model_copy(
                update={
                    "store_name": "other",
                    "uri": f"store://other/{pin.uri_path}",
                }
            ),
        )
        is None
    )
    assert (
        git_store_resolution_target(
            proof,
            pin=other_pin,
            logical_reference=reference,
        )
        is None
    )
    assert (
        git_store_resolution_target(
            proof,
            pin=pin,
            logical_reference=reference.model_copy(
                update={"uri": f"store://repo/{other_pin.uri_path}"}
            ),
        )
        is None
    )
    assert (
        git_store_resolution_target(
            proof,
            pin=pin,
            logical_reference=reference.model_copy(update={"locator": other_pin.locator}),
        )
        is None
    )


def test_git_store_target_cannot_bypass_validated_factory():
    pin = PinnedGitPath.parse_decoded(f"analysis/run.py@{'a' * 40}")
    remote = parse_git_remote_address(_GIT_REMOTE)
    assert pin is not None
    assert remote is not None
    reference = ExternalArtifactReference.for_git_store(
        store_name="repo",
        repository_path=pin.path.path,
        object_id=pin.object_id.value,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(TypeError, match="validated factory"):
        GitStoreResolutionTarget(
            logical_reference=reference,
            remote=remote,
            pin=pin,
            authority_binding_identity=sealed_binding_identity(),
            _factory_token=object(),
        )


def test_git_store_target_cannot_be_constructed_without_sealed_authority():
    pin = PinnedGitPath.parse_decoded(f"analysis/run.py@{'a' * 40}")
    remote = parse_git_remote_address(_GIT_REMOTE)
    assert pin is not None
    assert remote is not None
    reference = ExternalArtifactReference.for_git_store(
        store_name="repo",
        repository_path=pin.path.path,
        object_id=pin.object_id.value,
        content_hash=_sha256(b"x"),
    )

    with pytest.raises(ValueError, match="sealed authority identity"):
        GitStoreResolutionTarget(
            logical_reference=reference,
            remote=remote,
            pin=pin,
            authority_binding_identity=cast(StoreAuthorityBindingIdentity, None),
            _factory_token=artifact_resolution._GIT_STORE_TARGET_FACTORY_TOKEN,
        )


def test_store_relative_reference_git_resolves_end_to_end(tmp_path):
    # The typed target must reach GitResolver without becoming a generic git+ URI.
    data = b"pinned analysis code"
    proof = _store_proof(StoreKind.GIT, "https://example.com/org/repo.git", name="repo")
    commit = "b" * 40
    ref = store_relative_reference(proof, path=f"src/model.py@{commit}", content_hash=_sha256(data))
    assert ref is not None
    registry = ResolverRegistry(
        [_git_resolver(runner=_fake_git_runner(blob=data), cache_root=tmp_path)]
    )

    result = registry.resolve_prepared(ref)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == data
    assert result.uri == f"store://repo/src/model.py@{commit}"
