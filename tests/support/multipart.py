"""Inspect uploaded form fields and file metadata."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from datetime import datetime
from io import BytesIO

import httpx
from python_multipart import parse_form


def multipart_fields(request: httpx.Request) -> dict[str, str]:
    """Respect the declared boundary so file contents cannot masquerade as form fields."""

    fields = {}

    def record(field):
        fields[field.field_name.decode("utf-8")] = field.value.decode("utf-8")

    # The parser flushes the last file once more after delivering it.
    with ExitStack() as files:
        parse_form(
            {"Content-Type": request.headers["content-type"].encode()},
            BytesIO(request.read()),
            on_field=record,
            on_file=lambda file: files.callback(file.close),
        )
    return fields


def assert_source_file_metadata(
    metadata: dict[str, object],
    *,
    filename: str,
    content_type: str,
    content: bytes,
) -> None:
    assert metadata["source_file_name"] == filename
    assert metadata["source_file_content_type"] == content_type
    assert metadata["source_file_size_bytes"] == str(len(content))
    assert metadata["source_file_checksum"] == hashlib.sha256(content).hexdigest()
    datetime.fromisoformat(str(metadata["source_file_ingested_at"]))
