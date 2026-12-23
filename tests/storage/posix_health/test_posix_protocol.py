from __future__ import annotations

import json
import os

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import (
    environment,
    read_environment,
    registered_read_environment,
)

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


@pytest.mark.parametrize(
    ("candidate", "roots"),
    (
        ("/grant-sibling/store", ["/grant"]),
        ("/grant/../outside", ["/grant"]),
        ("/anywhere", []),
    ),
)
def test_lexically_denied_candidate_performs_no_filesystem_operation(
    monkeypatch: pytest.MonkeyPatch,
    candidate: str,
    roots: list[str],
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a denied candidate reached the filesystem")

    monkeypatch.setattr(helper, "_inspect_selected_directory", fail)

    assert helper.main(("helper",), environment(candidate, roots)) == helper.DENIED_EXIT


@pytest.mark.parametrize(
    "raw",
    (
        "",
        "{}",
        '{"candidate":"/grant","op":"inspect-directory","roots":["/grant"],"v":1} ',
        '{"candidate":"/grant","op":"inspect-directory","roots":["/grant"],"v":true}',
        '{"candidate":"relative","op":"inspect-directory","roots":["/grant"],"v":1}',
        '{"candidate":"/grant","extra":0,"op":"inspect-directory","roots":["/grant"],"v":1}',
    ),
)
def test_malformed_protocol_fails_before_filesystem_access(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a malformed request reached the filesystem")

    monkeypatch.setattr(helper.os, "open", fail)

    result = helper.main(
        ("helper",),
        {helper.LOCAL_FILESYSTEM_REQUEST_ENV: raw},
    )

    assert result == helper.FAILED_EXIT


@pytest.mark.parametrize(
    "payload_value",
    (
        {
            "v": 1,
            "op": "read-file",
            "candidate": "/grant/file",
            "roots": [],
            "max_bytes": 1,
        },
        {
            "v": 1,
            "op": "read-file",
            "candidate": "/grant/file",
            "roots": ["/grant"],
            "max_bytes": True,
        },
        {
            "v": 1,
            "op": "read-file",
            "candidate": "/grant/file",
            "roots": ["/grant"],
            "max_bytes": helper.MAX_LOCAL_FILESYSTEM_READ_BYTES + 1,
        },
        {
            "v": 1,
            "op": "read-registered-file",
            "store_root": "/grant/store",
            "locator": ["..", "secret"],
            "roots": ["/grant"],
            "max_bytes": 1,
        },
        {
            "v": 1,
            "op": "read-registered-file",
            "store_root": "/grant/store",
            "locator": [],
            "roots": ["/grant"],
            "max_bytes": 1,
        },
    ),
)
def test_malformed_read_protocol_fails_before_filesystem_access(
    monkeypatch: pytest.MonkeyPatch,
    payload_value: dict[str, object],
) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a malformed read request reached the filesystem")

    monkeypatch.setattr(helper.os, "open", fail)
    raw = json.dumps(
        payload_value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )

    result = helper.main(
        ("helper",),
        {helper.LOCAL_FILESYSTEM_REQUEST_ENV: raw},
    )

    assert result == helper.FAILED_EXIT


@pytest.mark.parametrize(
    "environment",
    (
        read_environment("/grant-sibling/file", "/grant", 1),
        registered_read_environment(
            "/grant-sibling/store",
            ["file"],
            "/grant",
            1,
        ),
    ),
)
def test_lexically_denied_read_performs_no_filesystem_operation(
    monkeypatch: pytest.MonkeyPatch,
    environment: dict[str, str],
) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a denied read reached the filesystem")

    monkeypatch.setattr(helper.os, "open", fail)

    assert helper.main(("helper",), environment) == helper.DENIED_EXIT


def test_read_protocol_accepts_exact_hard_reservation() -> None:
    parsed = helper._parse_request(
        read_environment(
            "/grant/file",
            "/grant",
            helper.MAX_LOCAL_FILESYSTEM_READ_BYTES,
        ),
    )

    assert isinstance(parsed, helper._DirectReadRequest)
    assert parsed.max_bytes == helper.MAX_LOCAL_FILESYSTEM_READ_BYTES


@pytest.mark.parametrize(
    "payload_value",
    (
        {
            "v": 1,
            "op": "enumerate-files",
            "roots": ["/grant"],
            "target_name": None,
            "max_files": True,
            "max_directories": 1,
        },
        {
            "v": 1,
            "op": "enumerate-files",
            "roots": ["/grant"],
            "target_name": None,
            "max_files": 1,
            "max_directories": helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS + 1,
        },
        {
            "v": 1,
            "op": "enumerate-files",
            "roots": [],
            "target_name": None,
            "max_files": 1,
            "max_directories": 1,
        },
        {
            "v": 1,
            "op": "enumerate-registered-files",
            "roots": ["/grant", "/other"],
            "store_root": "/grant/store",
            "target_name": "artifact.bin",
            "max_files": 1,
            "max_directories": 1,
        },
        {
            "v": 1,
            "op": "enumerate-files",
            "roots": ["/grant"],
            "target_name": "nested/name",
            "max_files": 1,
            "max_directories": 1,
        },
        {
            "v": 1,
            "op": "enumerate-files",
            "roots": ["/grant"],
            "target_name": None,
            "max_files": 1,
            "max_directories": 1,
            "extra": 0,
        },
    ),
)
def test_malformed_enumeration_protocol_fails_before_filesystem_access(
    monkeypatch: pytest.MonkeyPatch,
    payload_value: dict[str, object],
) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a malformed enumeration reached the filesystem")

    monkeypatch.setattr(helper.os, "open", fail)
    raw = json.dumps(
        payload_value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )

    result = helper.main(
        ("helper",),
        {helper.LOCAL_FILESYSTEM_REQUEST_ENV: raw},
    )

    assert result == helper.FAILED_EXIT
