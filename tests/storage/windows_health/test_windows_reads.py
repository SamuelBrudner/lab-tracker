from __future__ import annotations

import io
import json
from collections.abc import Sequence

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _CLOUD_TAG,
    _DIRECTORY,
    _FILE_HANDLE,
    _MOUNT_TAG,
    _REPARSE_DIRECTORY,
    _SYMLINK_TAG,
    ScriptedDirectoryApi,
    _read_request,
    _registered_read_request,
    _reparse_buffer,
)


def _snapshot(
    size: int,
    *,
    volume: int = 7,
    file_id: bytes = b"0123456789abcdef",
    last_write: int = 11,
    change: int = 12,
    file_type: int = 1,
    attributes: int = 0x80,
    tag: int = 0,
) -> helper._RegularFileSnapshot:
    return helper._RegularFileSnapshot(
        volume_serial_number=volume,
        file_id=file_id,
        end_of_file=size,
        last_write_time=last_write,
        change_time=change,
        file_type=file_type,
        file_attributes=attributes,
        reparse_tag=tag,
    )


def _direct_file_api(
    data: bytes,
    *,
    announced_size: int | None = None,
    snapshots: Sequence[helper._RegularFileSnapshot] | None = None,
) -> ScriptedDirectoryApi:
    size = len(data) if announced_size is None else announced_size
    stable = _snapshot(size)
    return ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20},
        file_children={(20, "artifact.bin"): _FILE_HANDLE},
        final_paths={10: "C:\\", 20: r"C:\grant"},
        file_data={_FILE_HANDLE: data},
        snapshots={_FILE_HANDLE: snapshots or (stable, stable)},
        attributes={_FILE_HANDLE: 0x80},
    )


def test_direct_read_preserves_opaque_bytes_at_exact_reservation_cap() -> None:
    data = b"\x00line one\r\nline two\x1a\xff"
    api = _direct_file_api(data)
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", len(data)),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_COMPLETE_EXIT
    assert output.getvalue() == data
    assert api.file_component_calls == [(20, "artifact.bin")]
    assert api.read_calls == [(_FILE_HANDLE, len(data)), (_FILE_HANDLE, 1)]
    assert api.snapshot_calls == [_FILE_HANDLE, _FILE_HANDLE]
    assert api.close_calls == [10, _FILE_HANDLE, 20]


def test_empty_file_uses_only_one_byte_eof_proof() -> None:
    api = _direct_file_api(b"")
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", 1),
        api=api,
        output=output,
    )

    assert result == helper.COMPLETE_EXIT
    assert output.getvalue() == b""
    assert api.read_calls == [(_FILE_HANDLE, 1)]


def test_large_file_is_streamed_in_fixed_bounded_readfile_chunks() -> None:
    data = b"a" * (64 * 1024) + b"\x00\r\n\x1a\xff"
    api = _direct_file_api(data)
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", len(data)),
        api=api,
        output=output,
    )

    assert result == helper.COMPLETE_EXIT
    assert output.getvalue() == data
    assert api.read_calls == [
        (_FILE_HANDLE, 64 * 1024),
        (_FILE_HANDLE, 5),
        (_FILE_HANDLE, 1),
    ]


def test_registered_nested_read_retains_store_as_its_scope_boundary() -> None:
    data = b"registered nested bytes"
    stable = _snapshot(len(data))
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={
            (10, "grant"): 20,
            (20, "store"): 30,
            (30, "nested"): 40,
        },
        file_children={(40, "artifact.bin"): _FILE_HANDLE},
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            30: r"C:\grant\store",
            40: r"C:\grant\store\nested",
        },
        file_data={_FILE_HANDLE: data},
        snapshots={_FILE_HANDLE: (stable, stable)},
        attributes={_FILE_HANDLE: 0x80},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _registered_read_request(
            r"C:\grant\store",
            ("nested", "artifact.bin"),
            r"C:\grant",
            len(data),
        ),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_COMPLETE_EXIT
    assert output.getvalue() == data
    assert api.component_calls == [
        (10, "grant"),
        (20, "store"),
        (30, "nested"),
    ]
    assert api.file_component_calls == [(40, "artifact.bin")]
    assert api.close_calls == [10, 20, _FILE_HANDLE, 40, 30]


def test_file_larger_than_reservation_fails_before_read_or_output() -> None:
    data = b"12345"
    api = _direct_file_api(data)
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", len(data) - 1),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert output.getvalue() == b""
    assert api.read_calls == []
    assert api.snapshot_calls == [_FILE_HANDLE]


def test_misleading_smaller_size_emits_only_bounded_eof_proof_then_fails() -> None:
    api = _direct_file_api(b"abc", announced_size=2)
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", 2),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert output.getvalue() == b"abc"
    assert api.read_calls == [(_FILE_HANDLE, 2), (_FILE_HANDLE, 1)]
    assert api.snapshot_calls == [_FILE_HANDLE]


def test_short_read_against_announced_size_fails_without_unbounded_retry() -> None:
    api = _direct_file_api(b"abc", announced_size=4)
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", 4),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert output.getvalue() == b""
    assert api.read_calls == [(_FILE_HANDLE, 4)]
    assert api.snapshot_calls == [_FILE_HANDLE]


@pytest.mark.parametrize(
    "after",
    (
        _snapshot(3, volume=8),
        _snapshot(3, file_id=b"fedcba9876543210"),
        _snapshot(4),
        _snapshot(3, last_write=13),
        _snapshot(3, change=14),
        _snapshot(3, file_type=2),
        _snapshot(3, attributes=0x400, tag=_CLOUD_TAG),
    ),
)
def test_same_handle_identity_size_timestamp_and_type_drift_fails(
    after: helper._RegularFileSnapshot,
) -> None:
    before = _snapshot(3)
    api = _direct_file_api(b"abc", snapshots=(before, after))
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", 3),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert output.getvalue() == b"abc"
    assert api.snapshot_calls == [_FILE_HANDLE, _FILE_HANDLE]


def test_non_name_surrogate_cloud_file_is_an_eligible_regular_object() -> None:
    data = b"hydrated cloud bytes"
    cloud = _snapshot(
        len(data),
        attributes=0x400,
        tag=_CLOUD_TAG,
    )
    api = _direct_file_api(data, snapshots=(cloud, cloud))
    api.attributes[_FILE_HANDLE] = 0x400
    api.tags[_FILE_HANDLE] = _CLOUD_TAG
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", len(data)),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_COMPLETE_EXIT
    assert output.getvalue() == data


@pytest.mark.parametrize(
    ("attributes", "tag"),
    (
        (_DIRECTORY, 0),
        (0x400, 0x8000001B),
    ),
)
def test_nonregular_or_ineligible_final_object_is_denied(
    attributes: int,
    tag: int,
) -> None:
    api = _direct_file_api(b"x")
    api.attributes[_FILE_HANDLE] = attributes
    api.tags[_FILE_HANDLE] = tag
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\artifact.bin", r"C:\grant", 1),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert output.getvalue() == b""
    assert api.snapshot_calls == []


def test_safe_final_symlink_is_explicitly_resolved_inside_direct_grant() -> None:
    data = b"safe target"
    stable = _snapshot(len(data))
    link = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"\??\C:\grant\target.bin",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20},
        file_children={
            (20, "link.bin"): 30,
            (20, "target.bin"): _FILE_HANDLE,
        },
        final_paths={10: "C:\\", 20: r"C:\grant"},
        file_data={_FILE_HANDLE: data},
        snapshots={_FILE_HANDLE: (stable, stable)},
        attributes={30: 0x400, _FILE_HANDLE: 0x80},
        tags={30: _SYMLINK_TAG},
        reparses={30: link},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\link.bin", r"C:\grant", len(data)),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_COMPLETE_EXIT
    assert output.getvalue() == data
    assert api.file_component_calls == [
        (20, "link.bin"),
        (20, "target.bin"),
    ]
    assert api.reparse_calls == [30]


def test_safe_intermediate_junction_is_resolved_before_final_file_open() -> None:
    data = b"junction target"
    stable = _snapshot(len(data))
    junction = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\grant\target",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={
            (10, "grant"): 20,
            (20, "link"): 30,
            (20, "target"): 40,
        },
        file_children={(40, "artifact.bin"): _FILE_HANDLE},
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            40: r"C:\grant\target",
        },
        file_data={_FILE_HANDLE: data},
        snapshots={_FILE_HANDLE: (stable, stable)},
        attributes={30: _REPARSE_DIRECTORY, _FILE_HANDLE: 0x80},
        tags={30: _MOUNT_TAG},
        reparses={30: junction},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(
            r"C:\grant\link\artifact.bin",
            r"C:\grant",
            len(data),
        ),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_COMPLETE_EXIT
    assert output.getvalue() == data
    assert api.component_calls == [
        (10, "grant"),
        (20, "link"),
        (20, "target"),
    ]
    assert api.file_component_calls == [(40, "artifact.bin")]


def test_escaping_final_symlink_is_denied_before_target_side_open() -> None:
    escaping = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"\??\C:\outside\secret.bin",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20},
        file_children={(20, "link.bin"): 30},
        final_paths={10: "C:\\", 20: r"C:\grant"},
        attributes={30: 0x400},
        tags={30: _SYMLINK_TAG},
        reparses={30: escaping},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\link.bin", r"C:\grant", 16),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert output.getvalue() == b""
    assert api.file_component_calls == [(20, "link.bin")]
    assert all(component != "outside" for _, component in api.component_calls)


def test_escaping_intermediate_junction_is_denied_before_outside_file_open() -> None:
    escaping = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\outside",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20, (20, "link"): 30},
        file_children={},
        final_paths={10: "C:\\", 20: r"C:\grant"},
        attributes={30: _REPARSE_DIRECTORY},
        tags={30: _MOUNT_TAG},
        reparses={30: escaping},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(
            r"C:\grant\link\secret.bin",
            r"C:\grant",
            16,
        ),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert output.getvalue() == b""
    assert api.component_calls == [(10, "grant"), (20, "link")]
    assert api.file_component_calls == []


def test_registered_locator_cannot_follow_alias_to_operator_grant_sibling() -> None:
    escaping = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"\??\C:\grant\sibling\secret.bin",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20, (20, "store"): 30},
        file_children={(30, "link.bin"): 40},
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            30: r"C:\grant\store",
        },
        attributes={40: 0x400},
        tags={40: _SYMLINK_TAG},
        reparses={40: escaping},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _registered_read_request(
            r"C:\grant\store",
            ("link.bin",),
            r"C:\grant",
            16,
        ),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert output.getvalue() == b""
    assert api.file_component_calls == [(30, "link.bin")]
    assert all(component != "sibling" for _, component in api.component_calls)


def test_replaced_registered_scope_uses_retained_original_store_handle() -> None:
    data = b"original store bytes"
    stable = _snapshot(len(data))

    class ReplacedStoreApi(ScriptedDirectoryApi):
        def open_component(self, parent: int, component: str) -> int:
            handle = super().open_component(parent, component)
            if (parent, component) == (20, "store"):
                assert handle == 30
                self.children[(20, "store")] = 31
            return handle

    api = ReplacedStoreApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20, (20, "store"): 30},
        file_children={
            (30, "artifact.bin"): _FILE_HANDLE,
            (31, "artifact.bin"): 99,
        },
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            30: r"C:\grant\store",
        },
        file_data={_FILE_HANDLE: data, 99: b"outside replacement"},
        snapshots={_FILE_HANDLE: (stable, stable)},
        attributes={_FILE_HANDLE: 0x80, 99: 0x80},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _registered_read_request(
            r"C:\grant\store",
            ("artifact.bin",),
            r"C:\grant",
            len(data),
        ),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_COMPLETE_EXIT
    assert output.getvalue() == data
    assert api.children[(20, "store")] == 31
    assert api.file_component_calls == [(30, "artifact.bin")]
    assert 99 not in api.snapshot_calls


def test_missing_final_file_has_distinct_fixed_status_and_no_output() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20},
        final_paths={10: "C:\\", 20: r"C:\grant"},
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _read_request(r"C:\grant\missing.bin", r"C:\grant", 16),
        api=api,
        output=output,
    )

    assert result == helper.LOCAL_FILESYSTEM_MISSING_EXIT
    assert output.getvalue() == b""


def test_missing_registered_intermediate_has_distinct_status_and_no_output() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20, (20, "store"): 30},
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            30: r"C:\grant\store",
        },
    )
    output = io.BytesIO()

    result = helper.execute_request(
        _registered_read_request(
            r"C:\grant\store",
            ("missing", "artifact.bin"),
            r"C:\grant",
            16,
        ),
        api=api,
        output=output,
    )

    assert result == helper.MISSING_EXIT
    assert output.getvalue() == b""
    assert api.file_component_calls == []


@pytest.mark.parametrize(
    "raw",
    (
        json.dumps(
            {
                "v": 1,
                "op": "read-file",
                "candidate": r"C:\grant\a",
                "roots": [r"C:\grant", r"C:\other"],
                "max_bytes": 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "v": 1,
                "op": "read-file",
                "candidate": r"C:\grant\a",
                "roots": [r"C:\grant"],
                "max_bytes": True,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "v": 1,
                "op": "read-file",
                "candidate": r"C:\grant\a",
                "roots": [r"C:\grant"],
                "max_bytes": 0,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "v": 1,
                "op": "read-file",
                "candidate": r"C:\grant\a",
                "roots": [r"C:\grant"],
                "max_bytes": 512 * 1024 * 1024 + 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "v": 1,
                "op": "read-registered-file",
                "store_root": r"C:\grant\store",
                "locator": ["..", "escape"],
                "roots": [r"C:\grant"],
                "max_bytes": 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    ),
)
def test_malformed_read_protocol_fails_before_native_io(raw: str) -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})

    result = helper.execute_request(raw, api=api, output=io.BytesIO())

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert api.root_calls == []


@pytest.mark.parametrize(
    "raw",
    (
        _read_request(r"C:\sibling\artifact.bin", r"C:\grant", 1),
        _registered_read_request(
            r"C:\sibling\store",
            ("artifact.bin",),
            r"C:\grant",
            1,
        ),
        _read_request(r"C:\grant\..\outside.bin", r"C:\grant", 1),
    ),
)
def test_lexically_denied_read_scope_performs_zero_native_io(raw: str) -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})

    result = helper.execute_request(raw, api=api, output=io.BytesIO())

    assert result == helper.DENIED_EXIT
    assert api.root_calls == []
    assert api.component_calls == []
    assert api.file_component_calls == []
