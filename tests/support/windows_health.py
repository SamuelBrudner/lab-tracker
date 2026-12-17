"""Common test data and controlled dependencies for windows health."""

from __future__ import annotations

import ctypes
import io
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

import lab_tracker._windows_local_store_health_helper as helper

_DIRECTORY = 0x10
_REPARSE_DIRECTORY = 0x410
_CLOUD_TAG = 0x9000001A
_MOUNT_TAG = 0xA0000003
_SYMLINK_TAG = 0xA000000C
_ROOT_HANDLE = 101
_CHILD_HANDLE = 202
_FILE_HANDLE = 303


def _request(candidate: str, roots: Sequence[str]) -> str:
    return json.dumps(
        {
            "v": 1,
            "op": "inspect-directory",
            "candidate": candidate,
            "roots": list(roots),
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _read_request(candidate: str, root: str, max_bytes: int) -> str:
    return json.dumps(
        {
            "v": 1,
            "op": "read-file",
            "candidate": candidate,
            "roots": [root],
            "max_bytes": max_bytes,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _registered_read_request(
    store_root: str,
    locator: Sequence[str],
    root: str,
    max_bytes: int,
) -> str:
    return json.dumps(
        {
            "v": 1,
            "op": "read-registered-file",
            "store_root": store_root,
            "locator": list(locator),
            "roots": [root],
            "max_bytes": max_bytes,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _enumerate_request(
    roots: Sequence[str],
    *,
    target_name: str | None = None,
    max_files: int = 16,
    max_directories: int = 16,
) -> str:
    return json.dumps(
        {
            "v": 1,
            "op": "enumerate-files",
            "roots": list(roots),
            "target_name": target_name,
            "max_files": max_files,
            "max_directories": max_directories,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _registered_enumerate_request(
    store_root: str,
    root: str,
    *,
    target_name: str | None = None,
    max_files: int = 16,
    max_directories: int = 16,
) -> str:
    return json.dumps(
        {
            "v": 1,
            "op": "enumerate-registered-files",
            "roots": [root],
            "store_root": store_root,
            "target_name": target_name,
            "max_files": max_files,
            "max_directories": max_directories,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _enumeration_payload(output: io.BytesIO) -> dict[str, object]:
    return cast(dict[str, object], json.loads(output.getvalue().decode("ascii")))


def _as_int(value: object) -> int:
    raw = getattr(value, "value", value)
    assert isinstance(raw, int)
    return raw


def _write_wide_string(raw_buffer: object, value: str) -> None:
    buffer = ctypes.cast(cast(Any, raw_buffer), ctypes.POINTER(ctypes.c_wchar))
    for index, character in enumerate(value):
        buffer[index] = character
    buffer[len(value)] = "\x00"


def _reparse_buffer(
    *,
    tag: int,
    substitute: str,
    print_name: str = "",
    relative: bool = False,
) -> bytes:
    substitute_raw = substitute.encode("utf-16-le")
    print_raw = print_name.encode("utf-16-le")
    path_buffer = substitute_raw + print_raw
    fixed = 12 if tag == _SYMLINK_TAG else 8
    payload_length = fixed + len(path_buffer)
    header = tag.to_bytes(4, "little") + payload_length.to_bytes(2, "little") + b"\0\0"
    names = (
        (0).to_bytes(2, "little")
        + len(substitute_raw).to_bytes(2, "little")
        + len(substitute_raw).to_bytes(2, "little")
        + len(print_raw).to_bytes(2, "little")
    )
    flags = (1 if relative else 0).to_bytes(4, "little") if tag == _SYMLINK_TAG else b""
    return header + names + flags + path_buffer


class FakeCreateFile:
    def __init__(self, handle: int = _ROOT_HANDLE) -> None:
        self.handle = handle
        self.calls: list[tuple[object, ...]] = []

    def __call__(self, *args: object) -> int:
        self.calls.append(tuple(_as_int(arg) if hasattr(arg, "value") else arg for arg in args))
        return self.handle


class FakeGetInformationEx:
    def __init__(
        self,
        *,
        attributes: Mapping[int, int] | None = None,
        tags: Mapping[int, int] | None = None,
        identities: Mapping[int, tuple[int, bytes]] | None = None,
        result: int = 1,
    ) -> None:
        self.attributes = dict(attributes or {})
        self.tags = dict(tags or {})
        self.identities = dict(identities or {})
        self.result = result
        self.calls: list[tuple[int, int, int]] = []

    def __call__(
        self,
        raw_handle: object,
        raw_class: object,
        raw_information: object,
        raw_size: object,
    ) -> int:
        handle = _as_int(raw_handle)
        information_class = _as_int(raw_class)
        self.calls.append((handle, information_class, _as_int(raw_size)))
        if self.result:
            if information_class == helper._FILE_ID_INFO_CLASS:
                volume, file_id = self.identities.get(
                    handle,
                    (1, b"i" * 16),
                )
                information = ctypes.cast(
                    cast(Any, raw_information),
                    ctypes.POINTER(helper._FILE_ID_INFO),
                )
                information.contents.VolumeSerialNumber = volume
                for index, value in enumerate(file_id):
                    information.contents.FileId.Identifier[index] = value
            else:
                information = ctypes.cast(
                    cast(Any, raw_information),
                    ctypes.POINTER(helper._FILE_ATTRIBUTE_TAG_INFO),
                )
                information.contents.FileAttributes = self.attributes.get(
                    handle,
                    _DIRECTORY,
                )
                information.contents.ReparseTag = self.tags.get(handle, 0)
        return self.result


class FakeGetFinalPath:
    def __init__(self, paths: Mapping[int, str] | None = None) -> None:
        self.paths = dict(
            paths
            or {
                _ROOT_HANDLE: "\\\\?\\C:\\",
                _CHILD_HANDLE: r"\\?\C:\store",
            }
        )
        self.calls: list[tuple[int, int, int]] = []

    def __call__(
        self,
        raw_handle: object,
        raw_buffer: object,
        raw_capacity: object,
        raw_flags: object,
    ) -> int:
        handle = _as_int(raw_handle)
        capacity = _as_int(raw_capacity)
        flags = _as_int(raw_flags)
        self.calls.append((handle, capacity, flags))
        path = self.paths[handle]
        units = len(path.encode("utf-16-le")) // 2
        if capacity <= units:
            return units
        _write_wide_string(raw_buffer, path)
        return units


class FakeDeviceIoControl:
    def __init__(self, data: bytes, *, result: int = 1) -> None:
        self.data = data
        self.result = result
        self.calls: list[tuple[int, int, object, int, int, object]] = []

    def __call__(
        self,
        raw_handle: object,
        raw_code: object,
        input_buffer: object,
        raw_input_size: object,
        output_buffer: object,
        raw_output_size: object,
        raw_returned: object,
        overlapped: object,
    ) -> int:
        self.calls.append(
            (
                _as_int(raw_handle),
                _as_int(raw_code),
                input_buffer,
                _as_int(raw_input_size),
                _as_int(raw_output_size),
                overlapped,
            )
        )
        if self.result:
            ctypes.memmove(output_buffer, self.data, len(self.data))
            returned = ctypes.cast(
                cast(Any, raw_returned),
                ctypes.POINTER(ctypes.c_uint32),
            )
            returned.contents.value = len(self.data)
        return self.result


class FakeCloseHandle:
    def __init__(self, result: int = 1) -> None:
        self.result = result
        self.calls: list[int] = []

    def __call__(self, raw_handle: object) -> int:
        self.calls.append(_as_int(raw_handle))
        return self.result


class FakeGetFileType:
    def __init__(self, result: int = 1) -> None:
        self.result = result
        self.calls: list[int] = []

    def __call__(self, raw_handle: object) -> int:
        self.calls.append(_as_int(raw_handle))
        return self.result


class FakeReadFile:
    def __init__(self, chunks: Sequence[bytes] = ()) -> None:
        self.chunks = list(chunks)
        self.calls: list[tuple[int, int]] = []

    def __call__(
        self,
        raw_handle: object,
        raw_buffer: object,
        raw_size: object,
        raw_returned: object,
        _overlapped: object,
    ) -> int:
        handle = _as_int(raw_handle)
        size = _as_int(raw_size)
        self.calls.append((handle, size))
        chunk = self.chunks.pop(0) if self.chunks else b""
        assert len(chunk) <= size
        ctypes.memmove(raw_buffer, chunk, len(chunk))
        returned = ctypes.cast(
            cast(Any, raw_returned),
            ctypes.POINTER(ctypes.c_uint32),
        )
        returned.contents.value = len(chunk)
        return 1


class FakeNtCreateFile:
    def __init__(
        self,
        outcomes: Sequence[tuple[int, int | None]] = ((0, _CHILD_HANDLE),),
        *,
        after_write: BaseException | None = None,
    ) -> None:
        self.outcomes = list(outcomes)
        self.after_write = after_write
        self.calls: list[dict[str, object]] = []

    def __call__(
        self,
        raw_output_handle: object,
        raw_desired_access: object,
        raw_object_attributes: object,
        _raw_io_status: object,
        allocation_size: object,
        raw_file_attributes: object,
        raw_share_access: object,
        raw_create_disposition: object,
        raw_create_options: object,
        ea_buffer: object,
        raw_ea_length: object,
    ) -> int:
        attributes = ctypes.cast(
            cast(Any, raw_object_attributes),
            ctypes.POINTER(helper._OBJECT_ATTRIBUTES),
        ).contents
        name = attributes.ObjectName.contents
        component = ctypes.string_at(name.Buffer, name.Length).decode("utf-16-le")
        self.calls.append(
            {
                "desired_access": _as_int(raw_desired_access),
                "parent": _as_int(attributes.RootDirectory),
                "component": component,
                "name_length": int(name.Length),
                "name_maximum_length": int(name.MaximumLength),
                "attributes": int(attributes.Attributes),
                "create_options": _as_int(raw_create_options),
                "share_access": _as_int(raw_share_access),
                "create_disposition": _as_int(raw_create_disposition),
                "file_attributes": _as_int(raw_file_attributes),
                "allocation_size": allocation_size,
                "ea_buffer": ea_buffer,
                "ea_length": _as_int(raw_ea_length),
            }
        )
        status, handle = self.outcomes.pop(0)
        if handle is not None:
            output = ctypes.cast(
                cast(Any, raw_output_handle),
                ctypes.POINTER(ctypes.c_void_p),
            )
            output.contents.value = handle
        if self.after_write is not None:
            raise self.after_write
        return status


def _raw_api(
    *,
    create_file: Callable[..., object] | None = None,
    get_information: Callable[..., object] | None = None,
    get_final_path: Callable[..., object] | None = None,
    device_io: Callable[..., object] | None = None,
    close_handle: Callable[..., object] | None = None,
    get_file_type: Callable[..., object] | None = None,
    read_file: Callable[..., object] | None = None,
    nt_create_file: Callable[..., object] | None = None,
    get_last_error: Callable[[], object] | None = None,
) -> helper.CtypesWindowsDirectoryApi:
    return helper.CtypesWindowsDirectoryApi(
        create_file=create_file or FakeCreateFile(),
        get_file_information_by_handle_ex=get_information or FakeGetInformationEx(),
        get_final_path_name_by_handle=get_final_path or FakeGetFinalPath(),
        device_io_control=device_io
        or FakeDeviceIoControl(
            _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute=r"\??\C:\store",
            )
        ),
        get_file_type=get_file_type or FakeGetFileType(),
        read_file=read_file or FakeReadFile(),
        close_handle=close_handle or FakeCloseHandle(),
        nt_create_file=nt_create_file or FakeNtCreateFile(),
        get_last_error=get_last_error,
    )


class ScriptedDirectoryApi:
    def __init__(
        self,
        *,
        roots: Mapping[str, int],
        children: Mapping[tuple[int, str], int],
        final_paths: Mapping[int, str],
        file_children: Mapping[tuple[int, str], int] | None = None,
        file_data: Mapping[int, bytes] | None = None,
        snapshots: Mapping[int, Sequence[helper._RegularFileSnapshot]] | None = None,
        read_results: Mapping[int, Sequence[bytes]] | None = None,
        attributes: Mapping[int, int] | None = None,
        tags: Mapping[int, int] | None = None,
        reparses: Mapping[int, bytes] | None = None,
        close_failures: Mapping[int, BaseException] | None = None,
        attribute_failure: BaseException | None = None,
    ) -> None:
        self.roots = dict(roots)
        self.children = dict(children)
        self.file_children = dict(file_children or {})
        self.file_data = dict(file_data or {})
        self.snapshots = {handle: list(values) for handle, values in (snapshots or {}).items()}
        self.read_results = {
            handle: list(values) for handle, values in (read_results or {}).items()
        }
        self.read_offsets: dict[int, int] = {}
        self.final_paths = dict(final_paths)
        self.attributes = dict(attributes or {})
        self.tags = dict(tags or {})
        self.reparses = dict(reparses or {})
        self.close_failures = dict(close_failures or {})
        self.attribute_failure = attribute_failure
        self.root_calls: list[str] = []
        self.component_calls: list[tuple[int, str]] = []
        self.file_component_calls: list[tuple[int, str]] = []
        self.snapshot_calls: list[int] = []
        self.read_calls: list[tuple[int, int]] = []
        self.attribute_calls: list[int] = []
        self.final_path_calls: list[int] = []
        self.reparse_calls: list[int] = []
        self.close_calls: list[int] = []

    def open_root(self, root: str) -> int:
        self.root_calls.append(root)
        try:
            return self.roots[root]
        except KeyError:
            raise helper.WindowsLocalStoreHealthDenied from None

    def open_component(self, parent: int, component: str) -> int:
        self.component_calls.append((parent, component))
        try:
            return self.children[(parent, component)]
        except KeyError:
            raise helper.WindowsLocalStoreHealthMissing from None

    def open_file_component(self, parent: int, component: str) -> int:
        self.file_component_calls.append((parent, component))
        try:
            return self.file_children[(parent, component)]
        except KeyError:
            raise helper.WindowsLocalStoreHealthMissing from None

    def file_attributes_and_reparse_tag(self, handle: int) -> tuple[int, int]:
        self.attribute_calls.append(handle)
        if self.attribute_failure is not None:
            raise self.attribute_failure
        return (
            self.attributes.get(handle, _DIRECTORY),
            self.tags.get(handle, 0),
        )

    def normalized_dos_path(self, handle: int) -> str:
        self.final_path_calls.append(handle)
        return self.final_paths[handle]

    def read_reparse_point(self, handle: int) -> bytes:
        self.reparse_calls.append(handle)
        return self.reparses[handle]

    def regular_file_snapshot(self, handle: int) -> helper._RegularFileSnapshot:
        self.snapshot_calls.append(handle)
        values = self.snapshots[handle]
        if len(values) > 1:
            return values.pop(0)
        return values[0]

    def read_file(self, handle: int, byte_count: int) -> bytes:
        self.read_calls.append((handle, byte_count))
        scripted = self.read_results.get(handle)
        if scripted:
            return scripted.pop(0)
        data = self.file_data.get(handle, b"")
        offset = self.read_offsets.get(handle, 0)
        chunk = data[offset : offset + byte_count]
        self.read_offsets[handle] = offset + len(chunk)
        return chunk

    def close(self, handle: int) -> None:
        self.close_calls.append(handle)
        failure = self.close_failures.get(handle)
        if failure is not None:
            raise failure


class TrackingDirectoryIterator:
    def __init__(
        self,
        entries: Sequence[helper._DirectoryEntry],
        *,
        failure: BaseException | None = None,
        close_failure: BaseException | None = None,
    ) -> None:
        self.entries = list(entries)
        self.failure = failure
        self.close_failure = close_failure
        self.closed = False

    def __iter__(self) -> TrackingDirectoryIterator:
        return self

    def __next__(self) -> helper._DirectoryEntry:
        if self.failure is not None:
            failure = self.failure
            self.failure = None
            raise failure
        if not self.entries:
            raise StopIteration
        return self.entries.pop(0)

    def close(self) -> None:
        assert not self.closed
        self.closed = True
        if self.close_failure is not None:
            raise self.close_failure


class ScriptedEnumerationApi:
    def __init__(
        self,
        *,
        roots: Mapping[str, int],
        children: Mapping[tuple[int, str], int],
        candidate_children: Mapping[tuple[int, str], int] | None = None,
        final_paths: Mapping[int, str],
        identities: Mapping[int, tuple[int, bytes]],
        candidate_identities: Mapping[int, tuple[int, bytes]] | None = None,
        candidate_file_types: Mapping[int, int] | None = None,
        listings: Mapping[int, Sequence[helper._DirectoryEntry]],
        attributes: Mapping[int, int] | None = None,
        tags: Mapping[int, int] | None = None,
        reparses: Mapping[int, bytes] | None = None,
        iterator_failures: Mapping[int, BaseException] | None = None,
        iterator_close_failures: Mapping[int, BaseException] | None = None,
        close_failures: Mapping[int, BaseException] | None = None,
        access_denied: Sequence[tuple[int, str]] = (),
    ) -> None:
        self.roots = dict(roots)
        self.children = dict(children)
        self.access_denied = frozenset(access_denied)
        self.child_keys_by_handle = {handle: key for key, handle in self.children.items()}
        self.candidate_children = dict(candidate_children or {})
        self.final_paths = dict(final_paths)
        self.identities = dict(identities)
        self.candidate_identities = dict(candidate_identities or {})
        self.candidate_file_types = dict(candidate_file_types or {})
        self.listings = {handle: list(entries) for handle, entries in listings.items()}
        self.candidate_records = {
            (parent, entry.name): entry
            for parent, entries in self.listings.items()
            for entry in entries
            if not entry.file_attributes & _DIRECTORY
        }
        self.candidate_keys_by_handle = {
            handle: key for key, handle in self.candidate_children.items()
        }
        self.next_candidate_handle = 10_000
        self.attributes = dict(attributes or {})
        self.tags = dict(tags or {})
        self.reparses = dict(reparses or {})
        self.iterator_failures = dict(iterator_failures or {})
        self.iterator_close_failures = dict(iterator_close_failures or {})
        self.close_failures = dict(close_failures or {})
        self.root_calls: list[str] = []
        self.component_calls: list[tuple[int, str]] = []
        self.alias_component_calls: list[tuple[int, str]] = []
        self.candidate_component_calls: list[tuple[int, str]] = []
        self.attribute_calls: list[int] = []
        self.final_path_calls: list[int] = []
        self.identity_calls: list[int] = []
        self.candidate_identity_calls: list[int] = []
        self.enumeration_calls: list[int] = []
        self.reparse_calls: list[int] = []
        self.close_calls: list[int] = []
        self.iterators: list[TrackingDirectoryIterator] = []

    def open_enumerable_root(self, root: str) -> int:
        self.root_calls.append(root)
        try:
            return self.roots[root]
        except KeyError:
            raise helper.WindowsLocalStoreHealthDenied from None

    def _deny_access(self, parent: int, component: str) -> None:
        if (parent, component) in self.access_denied:
            raise helper.WindowsLocalStoreHealthAccessDenied

    def open_enumerable_component(self, parent: int, component: str) -> int:
        self.component_calls.append((parent, component))
        self._deny_access(parent, component)
        try:
            return self.children[(parent, component)]
        except KeyError:
            raise helper.WindowsLocalStoreHealthMissing from None

    def open_component(self, parent: int, component: str) -> int:
        self.alias_component_calls.append((parent, component))
        self._deny_access(parent, component)
        try:
            return self.children[(parent, component)]
        except KeyError:
            raise helper.WindowsLocalStoreHealthMissing from None

    def open_candidate_component(self, parent: int, component: str) -> int:
        self.candidate_component_calls.append((parent, component))
        self._deny_access(parent, component)
        key = (parent, component)
        record = self.candidate_records.get(key)
        if record is None:
            record = next(
                (
                    entry
                    for entry in self.listings.get(parent, ())
                    if entry.name == component
                    and (not entry.file_attributes & _DIRECTORY or key in self.candidate_children)
                ),
                None,
            )
        if record is None:
            raise helper.WindowsLocalStoreHealthMissing
        self.candidate_records[key] = record
        handle = self.candidate_children.get(key)
        if handle is None:
            while (
                self.next_candidate_handle in self.candidate_keys_by_handle
                or self.next_candidate_handle in self.roots.values()
                or self.next_candidate_handle in self.children.values()
            ):
                self.next_candidate_handle += 1
            handle = self.next_candidate_handle
            self.next_candidate_handle += 1
            self.candidate_children[key] = handle
            self.candidate_keys_by_handle[handle] = key
        return handle

    def file_attributes_and_reparse_tag(self, handle: int) -> tuple[int, int]:
        self.attribute_calls.append(handle)
        record = (
            self.candidate_records[self.candidate_keys_by_handle[handle]]
            if handle in self.candidate_keys_by_handle
            else None
        )
        return (
            self.attributes.get(
                handle,
                _DIRECTORY if record is None else record.file_attributes,
            ),
            self.tags.get(
                handle,
                0 if record is None else record.reparse_tag,
            ),
        )

    def normalized_dos_path(self, handle: int) -> str:
        self.final_path_calls.append(handle)
        return self.final_paths[handle]

    def directory_identity(self, handle: int) -> tuple[int, bytes]:
        self.identity_calls.append(handle)
        exact = self.identities.get(handle)
        if exact is not None:
            return exact
        parent, component = self.child_keys_by_handle[handle]
        record = next(
            entry
            for entry in self.listings[parent]
            if entry.name == component and entry.file_attributes & _DIRECTORY
        )
        return (self.identities[parent][0], record.file_id)

    def candidate_file_identity(
        self,
        handle: int,
    ) -> tuple[int, bytes] | None:
        self.candidate_identity_calls.append(handle)
        if self.candidate_file_types.get(handle, 1) != 1:
            return None
        exact = self.candidate_identities.get(handle)
        if exact is not None:
            return exact
        parent, component = self.candidate_keys_by_handle[handle]
        return (
            self.identities[parent][0],
            self.candidate_records[(parent, component)].file_id,
        )

    def enumerate_directory(
        self,
        handle: int,
    ) -> TrackingDirectoryIterator:
        self.enumeration_calls.append(handle)
        iterator = TrackingDirectoryIterator(
            self.listings[handle],
            failure=self.iterator_failures.get(handle),
            close_failure=self.iterator_close_failures.get(handle),
        )
        self.iterators.append(iterator)
        return iterator

    def read_reparse_point(self, handle: int) -> bytes:
        self.reparse_calls.append(handle)
        return self.reparses[handle]

    def close(self, handle: int) -> None:
        self.close_calls.append(handle)
        failure = self.close_failures.get(handle)
        if failure is not None:
            raise failure


def _entry(
    name: str,
    *,
    attributes: int = 0x80,
    tag: int = 0,
    identity_byte: bytes | None = None,
    identity: bytes | None = None,
) -> helper._DirectoryEntry:
    assert identity is None or len(identity) == 16
    assert identity is None or identity_byte is None
    if identity is not None:
        file_id = identity
    else:
        file_id = (
            (name.encode("utf-8") + b"\0" * 16)[:16]
            if identity_byte is None
            else identity_byte * 16
        )
    return helper._DirectoryEntry(
        name,
        attributes,
        tag,
        file_id,
    )
