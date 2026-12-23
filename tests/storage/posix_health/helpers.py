from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import lab_tracker._local_store_health_helper as helper


def payload(candidate: str, roots: list[str]) -> str:
    return json.dumps(
        {
            "v": helper.LOCAL_FILESYSTEM_PROTOCOL_VERSION,
            "op": helper.INSPECT_DIRECTORY_OPERATION,
            "candidate": candidate,
            "roots": roots,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def environment(candidate: str, roots: list[str]) -> dict[str, str]:
    return {helper.LOCAL_FILESYSTEM_REQUEST_ENV: payload(candidate, roots)}


def read_payload(candidate: str, root: str, max_bytes: int) -> str:
    return json.dumps(
        {
            "v": helper.LOCAL_FILESYSTEM_PROTOCOL_VERSION,
            "op": helper.READ_FILE_OPERATION,
            "candidate": candidate,
            "roots": [root],
            "max_bytes": max_bytes,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def read_environment(
    candidate: str,
    root: str,
    max_bytes: int,
) -> dict[str, str]:
    return {
        helper.LOCAL_FILESYSTEM_REQUEST_ENV: read_payload(
            candidate,
            root,
            max_bytes,
        )
    }


def registered_read_payload(
    store_root: str,
    locator: list[str],
    root: str,
    max_bytes: int,
) -> str:
    return json.dumps(
        {
            "v": helper.LOCAL_FILESYSTEM_PROTOCOL_VERSION,
            "op": helper.READ_REGISTERED_FILE_OPERATION,
            "store_root": store_root,
            "locator": locator,
            "roots": [root],
            "max_bytes": max_bytes,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def registered_read_environment(
    store_root: str,
    locator: list[str],
    root: str,
    max_bytes: int,
) -> dict[str, str]:
    return {
        helper.LOCAL_FILESYSTEM_REQUEST_ENV: registered_read_payload(
            store_root,
            locator,
            root,
            max_bytes,
        )
    }


def enumeration_payload(
    roots: list[str],
    *,
    target_name: str | None,
    max_files: int,
    max_directories: int,
    store_root: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "v": helper.LOCAL_FILESYSTEM_PROTOCOL_VERSION,
        "op": (
            helper.ENUMERATE_REGISTERED_FILES_OPERATION
            if store_root is not None
            else helper.ENUMERATE_FILES_OPERATION
        ),
        "roots": roots,
        "target_name": target_name,
        "max_files": max_files,
        "max_directories": max_directories,
    }
    if store_root is not None:
        payload["store_root"] = store_root
    return json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def enumeration_environment(
    roots: list[str],
    *,
    target_name: str | None,
    max_files: int,
    max_directories: int,
    store_root: str | None = None,
) -> dict[str, str]:
    return {
        helper.LOCAL_FILESYSTEM_REQUEST_ENV: enumeration_payload(
            roots,
            target_name=target_name,
            max_files=max_files,
            max_directories=max_directories,
            store_root=store_root,
        )
    }


def completed_enumeration(
    roots: list[Path],
    *,
    target_name: str | None = None,
    max_files: int = helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
    max_directories: int = helper.MAX_LOCAL_FILESYSTEM_ENUMERATION_ITEMS,
    store_root: Path | None = None,
) -> tuple[subprocess.CompletedProcess[bytes], dict[str, object] | None]:
    completed = run_raw_helper(
        enumeration_environment(
            [os.fspath(root) for root in roots],
            target_name=target_name,
            max_files=max_files,
            max_directories=max_directories,
            store_root=None if store_root is None else os.fspath(store_root),
        )
    )
    response = json.loads(completed.stdout) if completed.stdout else None
    return completed, response


def run_raw_helper(environment: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and helper path
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            os.fspath(Path(helper.__file__).resolve()),
        ],
        check=False,
        capture_output=True,
        env=environment,
    )
