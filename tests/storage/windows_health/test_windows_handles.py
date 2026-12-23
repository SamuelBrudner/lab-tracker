from __future__ import annotations

import ctypes
from collections.abc import Sequence

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _CHILD_HANDLE,
    _DIRECTORY,
    _FILE_HANDLE,
    _MOUNT_TAG,
    _ROOT_HANDLE,
    FakeCloseHandle,
    FakeCreateFile,
    FakeDeviceIoControl,
    FakeGetFileType,
    FakeGetFinalPath,
    FakeGetInformationEx,
    FakeNtCreateFile,
    FakeReadFile,
    _as_int,
    _raw_api,
    _reparse_buffer,
)


def test_public_protocol_constants_are_fixed() -> None:
    assert helper.LOCAL_FILESYSTEM_REQUEST_ENV == "LAB_TRACKER_INTERNAL_LOCAL_FILESYSTEM_REQUEST"
    assert helper.LOCAL_FILESYSTEM_PROTOCOL_VERSION == 1
    assert helper.LOCAL_FILESYSTEM_REQUEST_VERSION == 1
    assert helper.LOCAL_FILESYSTEM_INSPECT_DIRECTORY_OP == "inspect-directory"
    assert helper.LOCAL_FILESYSTEM_READ_FILE_OP == "read-file"
    assert helper.LOCAL_FILESYSTEM_READ_REGISTERED_FILE_OP == "read-registered-file"
    assert helper.LOCAL_FILESYSTEM_ENUMERATE_FILES_OP == "enumerate-files"
    assert helper.LOCAL_FILESYSTEM_ENUMERATE_REGISTERED_FILES_OP == "enumerate-registered-files"
    assert helper.LOCAL_FILESYSTEM_COMPLETE_EXIT == 0
    assert helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT == 0
    assert helper.LOCAL_FILESYSTEM_DENIED_EXIT == 2
    assert helper.LOCAL_FILESYSTEM_FAILED_EXIT == 3
    assert helper.LOCAL_FILESYSTEM_MISSING_EXIT == 4
    assert helper.INSPECT_DIRECTORY_OPERATION == "inspect-directory"
    assert helper.READ_FILE_OPERATION == "read-file"
    assert helper.READ_REGISTERED_FILE_OPERATION == "read-registered-file"
    assert helper.ENUMERATE_FILES_OPERATION == "enumerate-files"
    assert helper.ENUMERATE_REGISTERED_FILES_OPERATION == "enumerate-registered-files"
    assert helper.COMPLETE_EXIT == 0
    assert helper.ACCESSIBLE_EXIT == 0
    assert helper.DENIED_EXIT == 2
    assert helper.FAILED_EXIT == 3
    assert helper.MISSING_EXIT == 4
    assert helper.MAX_LOCAL_FILESYSTEM_REQUEST_BYTES == 24 * 1024
    assert helper.MAX_LOCAL_FILESYSTEM_ROOTS == 64
    assert helper.MAX_LOCAL_FILESYSTEM_SELECTED_ROOTS == 64
    assert helper.MAX_LOCAL_FILESYSTEM_READ_BYTES == 512 * 1024 * 1024
    assert helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS == 4096
    assert helper.MAX_LOCAL_FILESYSTEM_ENUMERATED_FILES == 4096
    assert helper.MAX_LOCAL_FILESYSTEM_ENUMERATED_DIRECTORIES == 4096
    assert helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_METADATA_BYTES == 8 * 1024 * 1024


def test_windows_ctypes_structures_match_the_native_abi() -> None:
    assert ctypes.sizeof(helper._FILE_ATTRIBUTE_TAG_INFO) == 8
    assert helper._FILE_ATTRIBUTE_TAG_INFO.FileAttributes.offset == 0
    assert helper._FILE_ATTRIBUTE_TAG_INFO.ReparseTag.offset == 4
    assert helper._OBJECT_ATTRIBUTES.RootDirectory.offset in (4, 8)
    assert ctypes.sizeof(helper._IO_STATUS_BLOCK) in (8, 16)
    assert ctypes.sizeof(helper._FILE_BASIC_INFO) == 40
    assert ctypes.sizeof(helper._FILE_STANDARD_INFO) == 24
    assert ctypes.sizeof(helper._FILE_ID_INFO) == 24


def test_create_file_anchors_only_a_drive_root_with_exact_flags() -> None:
    create = FakeCreateFile()
    api = _raw_api(create_file=create)

    assert api.open_root("C:\\") == _ROOT_HANDLE
    assert create.calls == [
        (
            "\\\\?\\C:\\",
            0xA0,
            0x7,
            None,
            3,
            0x02200000,
            None,
        )
    ]


def test_ntcreatefile_uses_one_component_no_follow_contract() -> None:
    nt_create = FakeNtCreateFile()
    api = _raw_api(nt_create_file=nt_create)

    assert api.open_component(_ROOT_HANDLE, "données-🧪") == _CHILD_HANDLE
    assert nt_create.calls == [
        {
            "desired_access": 0xA0,
            "parent": _ROOT_HANDLE,
            "component": "données-🧪",
            "name_length": len("données-🧪".encode("utf-16-le")),
            "name_maximum_length": len("données-🧪".encode("utf-16-le")) + 2,
            "attributes": 0x1000,
            "create_options": 0x00200000,
            "share_access": 0x7,
            "create_disposition": 1,
            "file_attributes": 0,
            "allocation_size": None,
            "ea_buffer": None,
            "ea_length": 0,
        }
    ]


def test_ntcreatefile_opens_final_file_once_for_synchronous_bounded_read() -> None:
    nt_create = FakeNtCreateFile(((0, _FILE_HANDLE),))
    api = _raw_api(nt_create_file=nt_create)

    assert api.open_file_component(_ROOT_HANDLE, "artifact.bin") == _FILE_HANDLE
    assert nt_create.calls == [
        {
            "desired_access": 0x00100081,
            "parent": _ROOT_HANDLE,
            "component": "artifact.bin",
            "name_length": len("artifact.bin".encode("utf-16-le")),
            "name_maximum_length": len("artifact.bin".encode("utf-16-le")) + 2,
            "attributes": 0x1000,
            "create_options": 0x00200060,
            "share_access": 0x7,
            "create_disposition": 1,
            "file_attributes": 0,
            "allocation_size": None,
            "ea_buffer": None,
            "ea_length": 0,
        }
    ]


def test_ntcreatefile_opens_enumerable_directory_with_exact_contract() -> None:
    nt_create = FakeNtCreateFile(((0, _CHILD_HANDLE),))
    api = _raw_api(nt_create_file=nt_create)

    assert api.open_enumerable_component(_ROOT_HANDLE, "recovery") == _CHILD_HANDLE
    assert nt_create.calls == [
        {
            "desired_access": 0xA1,
            "parent": _ROOT_HANDLE,
            "component": "recovery",
            "name_length": len("recovery".encode("utf-16-le")),
            "name_maximum_length": len("recovery".encode("utf-16-le")) + 2,
            "attributes": 0x1000,
            "create_options": 0x00200001,
            "share_access": 0x7,
            "create_disposition": 1,
            "file_attributes": 0,
            "allocation_size": None,
            "ea_buffer": None,
            "ea_length": 0,
        }
    ]


def test_ntcreatefile_opens_candidate_for_attributes_only_without_recall() -> None:
    nt_create = FakeNtCreateFile(((0, _FILE_HANDLE),))
    api = _raw_api(nt_create_file=nt_create)

    assert api.open_candidate_component(_ROOT_HANDLE, "artifact.bin") == _FILE_HANDLE
    assert nt_create.calls == [
        {
            "desired_access": 0x80,
            "parent": _ROOT_HANDLE,
            "component": "artifact.bin",
            "name_length": len("artifact.bin".encode("utf-16-le")),
            "name_maximum_length": len("artifact.bin".encode("utf-16-le")) + 2,
            "attributes": 0x1000,
            "create_options": 0x00600000,
            "share_access": 0x7,
            "create_disposition": 1,
            "file_attributes": 0,
            "allocation_size": None,
            "ea_buffer": None,
            "ea_length": 0,
        }
    ]


def test_candidate_identity_reads_only_exact_disk_handle_identity() -> None:
    file_id = bytes(range(16))
    information = FakeGetInformationEx(identities={_FILE_HANDLE: (0x1234, file_id)})
    file_type = FakeGetFileType(1)
    api = _raw_api(
        get_information=information,
        get_file_type=file_type,
    )

    assert api.candidate_file_identity(_FILE_HANDLE) == (0x1234, file_id)
    assert file_type.calls == [_FILE_HANDLE]
    assert information.calls == [(_FILE_HANDLE, helper._FILE_ID_INFO_CLASS, 24)]


def test_candidate_identity_skips_special_handle_without_identity_query() -> None:
    information = FakeGetInformationEx()
    file_type = FakeGetFileType(2)
    api = _raw_api(
        get_information=information,
        get_file_type=file_type,
    )

    assert api.candidate_file_identity(_FILE_HANDLE) is None
    assert file_type.calls == [_FILE_HANDLE]
    assert information.calls == []


def test_create_file_opens_enumerable_drive_root_with_exact_access() -> None:
    create = FakeCreateFile()
    api = _raw_api(create_file=create)

    assert api.open_enumerable_root("C:\\") == _ROOT_HANDLE
    assert create.calls == [
        (
            "\\\\?\\C:\\",
            0xA1,
            0x7,
            None,
            3,
            0x02200000,
            None,
        )
    ]


@pytest.mark.parametrize("status", (0xC000000D, 0xC000050B))
def test_enumerable_component_keeps_exact_dont_reparse_retry(
    status: int,
) -> None:
    nt_create = FakeNtCreateFile(((status, 303), (0, _CHILD_HANDLE)))
    close = FakeCloseHandle()
    api = _raw_api(nt_create_file=nt_create, close_handle=close)

    assert api.open_enumerable_component(_ROOT_HANDLE, "recovery") == _CHILD_HANDLE
    assert [call["attributes"] for call in nt_create.calls] == [0x1000, 0]
    assert [call["desired_access"] for call in nt_create.calls] == [0xA1, 0xA1]
    assert [call["create_options"] for call in nt_create.calls] == [
        0x00200001,
        0x00200001,
    ]
    assert close.calls == [303]


def _directory_information_buffer(
    records: Sequence[tuple[str, int, int, bytes]],
) -> bytes:
    buffer = bytearray(64 * 1024)
    offset = 0
    for index, (name, attributes, tag, file_id) in enumerate(records):
        raw_name = name.encode("utf-16-le")
        assert len(file_id) == 16
        record_size = (88 + len(raw_name) + 7) & ~7
        next_offset = 0 if index == len(records) - 1 else record_size
        buffer[offset : offset + 4] = next_offset.to_bytes(4, "little")
        buffer[offset + 56 : offset + 60] = attributes.to_bytes(4, "little")
        buffer[offset + 60 : offset + 64] = len(raw_name).to_bytes(4, "little")
        buffer[offset + 68 : offset + 72] = tag.to_bytes(4, "little")
        buffer[offset + 72 : offset + 88] = file_id
        buffer[offset + 88 : offset + 88 + len(raw_name)] = raw_name
        offset += record_size
    return bytes(buffer)


class FakeDirectoryQuery:
    def __init__(self, buffers: Sequence[bytes]) -> None:
        self.buffers = list(buffers)
        self.calls: list[tuple[int, int, int]] = []

    def __call__(
        self,
        raw_handle: object,
        raw_class: object,
        raw_information: object,
        raw_size: object,
    ) -> int:
        self.calls.append((_as_int(raw_handle), _as_int(raw_class), _as_int(raw_size)))
        if not self.buffers:
            return 0
        data = self.buffers.pop(0)
        ctypes.memmove(raw_information, data, len(data))
        return 1


def test_native_directory_query_restarts_then_continues_on_same_handle() -> None:
    first = _directory_information_buffer((("first.bin", 0x80, 0, b"a" * 16),))
    second = _directory_information_buffer((("nested", _DIRECTORY, 0, b"b" * 16),))
    query = FakeDirectoryQuery((first, second))
    api = _raw_api(get_information=query, get_last_error=lambda: 18)

    assert list(api.enumerate_directory(_ROOT_HANDLE)) == [
        helper._DirectoryEntry("first.bin", 0x80, 0, b"a" * 16),
        helper._DirectoryEntry("nested", _DIRECTORY, 0, b"b" * 16),
    ]
    assert query.calls == [
        (_ROOT_HANDLE, 0x14, 64 * 1024),
        (_ROOT_HANDLE, 0x13, 64 * 1024),
        (_ROOT_HANDLE, 0x13, 64 * 1024),
    ]


def test_directory_query_accepts_only_no_more_files_as_clean_end() -> None:
    query = FakeDirectoryQuery(())
    api = _raw_api(get_information=query, get_last_error=lambda: 5)

    with pytest.raises(helper.WindowsLocalStoreHealthDenied):
        list(api.enumerate_directory(_ROOT_HANDLE))


def test_directory_query_skips_dot_entries_before_clean_end() -> None:
    query = FakeDirectoryQuery(
        (
            _directory_information_buffer(
                (
                    (".", _DIRECTORY, 0, b"." * 16),
                    ("..", _DIRECTORY, 0, b":" * 16),
                )
            ),
        )
    )
    api = _raw_api(get_information=query, get_last_error=lambda: 18)

    assert list(api.enumerate_directory(_ROOT_HANDLE)) == []
    assert [information_class for _, information_class, _ in query.calls] == [
        0x14,
        0x13,
    ]


def test_file_id_extd_directory_parser_validates_the_native_abi() -> None:
    valid = _directory_information_buffer(
        (
            (".", _DIRECTORY, 0, b"." * 16),
            ("..", _DIRECTORY, 0, b":" * 16),
            ("données-🧪.bin", 0x80, 0, b"f" * 16),
        )
    )
    assert helper._parse_file_id_extd_directory_info(valid) == (
        helper._DirectoryEntry("données-🧪.bin", 0x80, 0, b"f" * 16),
    )

    malformed: list[bytes] = []
    for next_offset in (80, 89, 64 * 1024 + 8):
        changed = bytearray(valid)
        changed[:4] = next_offset.to_bytes(4, "little")
        malformed.append(bytes(changed))
    odd_length = bytearray(_directory_information_buffer((("name", 0x80, 0, b"x" * 16),)))
    odd_length[60:64] = (3).to_bytes(4, "little")
    malformed.append(bytes(odd_length))
    overrun = bytearray(valid)
    overrun[60:64] = (0x1_0000).to_bytes(4, "little")
    malformed.append(bytes(overrun))
    invalid_utf16 = bytearray(_directory_information_buffer((("x", 0x80, 0, b"x" * 16),)))
    invalid_utf16[88:90] = b"\x00\xd8"
    malformed.append(bytes(invalid_utf16))
    for raw in malformed:
        with pytest.raises(helper.WindowsLocalStoreHealthDenied):
            helper._parse_file_id_extd_directory_info(raw)


def test_ctypes_readfile_is_binary_and_strictly_bounded() -> None:
    raw = b"\x00line\r\n\x1a\xff"
    read = FakeReadFile((raw,))
    api = _raw_api(read_file=read)

    assert api.read_file(_FILE_HANDLE, len(raw)) == raw
    assert read.calls == [(_FILE_HANDLE, len(raw))]


@pytest.mark.parametrize("status", (0xC000000D, 0xC000050B))
def test_ntcreatefile_safe_fallback_closes_stray_output(status: int) -> None:
    nt_create = FakeNtCreateFile(((status, 303), (0, _CHILD_HANDLE)))
    close = FakeCloseHandle()
    api = _raw_api(nt_create_file=nt_create, close_handle=close)

    assert api.open_component(_ROOT_HANDLE, "store") == _CHILD_HANDLE
    assert [call["attributes"] for call in nt_create.calls] == [0x1000, 0]
    assert [call["create_options"] for call in nt_create.calls] == [
        0x00200000,
        0x00200000,
    ]
    assert close.calls == [303]


def test_ntcreatefile_baseexception_closes_written_output() -> None:
    nt_create = FakeNtCreateFile(
        ((0, _CHILD_HANDLE),),
        after_write=KeyboardInterrupt("private detail"),
    )
    close = FakeCloseHandle()
    api = _raw_api(nt_create_file=nt_create, close_handle=close)

    with pytest.raises(KeyboardInterrupt, match="private detail"):
        api.open_component(_ROOT_HANDLE, "store")
    assert close.calls == [_CHILD_HANDLE]


def test_device_io_control_uses_exact_fsctl_and_bounded_buffer() -> None:
    raw = _reparse_buffer(tag=_MOUNT_TAG, substitute=r"\??\C:\allowed")
    device_io = FakeDeviceIoControl(raw)
    api = _raw_api(device_io=device_io)

    assert api.read_reparse_point(_CHILD_HANDLE) == raw
    assert device_io.calls == [(_CHILD_HANDLE, 0x000900A8, None, 0, 16 * 1024, None)]


def test_final_path_adapter_accepts_only_strict_dos_namespace() -> None:
    api = _raw_api(get_final_path=FakeGetFinalPath({_CHILD_HANDLE: r"\\?\D:\data\store"}))
    assert api.normalized_dos_path(_CHILD_HANDLE) == r"D:\data\store"

    for unsafe in (
        r"\\?\UNC\server\share",
        r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\\",
        r"\\?\GLOBALROOT\Device\HarddiskVolume1",
    ):
        api = _raw_api(get_final_path=FakeGetFinalPath({_CHILD_HANDLE: unsafe}))
        with pytest.raises(helper.WindowsLocalStoreHealthDenied):
            api.normalized_dos_path(_CHILD_HANDLE)


@pytest.mark.parametrize(
    "component",
    (
        "",
        ".",
        "..",
        r"nested\store",
        "nested/store",
        "store.",
        "store ",
        "artifact:stream",
        "NUL",
        "con.txt",
        "line\nbreak",
        "\ud800",
    ),
)
def test_native_component_adapter_rejects_aliasing_names_before_io(
    component: str,
) -> None:
    nt_create = FakeNtCreateFile()
    api = _raw_api(nt_create_file=nt_create)

    with pytest.raises(helper.WindowsLocalStoreHealthError):
        api.open_component(_ROOT_HANDLE, component)
    assert nt_create.calls == []
