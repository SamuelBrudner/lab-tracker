"""Read the text fields of an upload received by an HTTP test double."""

from __future__ import annotations

from contextlib import ExitStack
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
