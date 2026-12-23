"""Check the SDK and MCP upload paths against a receiver that streams multipart files."""

from __future__ import annotations

import hashlib
import random
import tracemalloc
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from python_multipart import create_form_parser

from lab_tracker.mcp_api_client import (
    LabTrackerAPIClient,
    LabTrackerAPIValidationError,
    MCPSettings,
)
from lab_tracker_client import LabTracker, LTValidationError
from lab_tracker_client.transport import MAX_UPLOAD_BYTES

VIZ_ID = "77777777-7777-4777-8777-777777777777"
MIB = 1024 * 1024


class UploadReceiver(httpx.BaseTransport):
    """Consume the request stream as it arrives and reject the first upload."""

    def __init__(self):
        self.received = []
        self.requests = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        if request.url.path == "/auth/login":
            return httpx.Response(200, json={"data": {"access_token": "token"}})

        files = []
        # MockTransport reads the entire request before calling its handler.
        # Parse each chunk here and spool files to disk to bound the receiver's cost.
        parser = create_form_parser(
            {"Content-Type": request.headers["content-type"].encode()},
            on_field=None,
            on_file=files.append,
            config={"MAX_MEMORY_FILE_SIZE": 65536},
        )
        for chunk in request.stream:
            parser.write(chunk)
        parser.finalize()
        [file] = files
        with closing(file):
            assert file.field_name == b"file"
            file.file_object.seek(0)
            digest = hashlib.sha256()
            while chunk := file.file_object.read(65536):
                digest.update(chunk)
            self.received.append((request.url.path, file.size, digest.digest()))
        if len(self.received) == 1:
            return httpx.Response(401, json={"error": {"message": "expired"}})
        if request.url.path == "/notes/upload-file":
            return httpx.Response(201, json={"data": {"note_id": "uploaded"}})
        return httpx.Response(200, json={"data": {"viz_id": VIZ_ID}})


def _upload(surface, receiver, path):
    credentials = {"base_url": "http://testserver", "username": "u", "password": "p"}
    if surface == "sdk":
        with LabTracker(**credentials, transport=receiver) as client:
            note = client.upload_note_file(project_id="project-1", file_path=path)
            assert note.id == "uploaded"
    else:
        settings = MCPSettings(**credentials)
        with closing(LabTrackerAPIClient(settings, transport=receiver)) as client:
            result = client.upload_visualization_file(viz_id=VIZ_ID, file_path=str(path))
            assert result["data"]["viz_id"] == VIZ_ID


@pytest.mark.parametrize("surface", ["sdk", "mcp"])
def test_oversize_upload_is_rejected_before_any_request(tmp_path: Path, surface) -> None:
    path = tmp_path / "oversize.bin"
    with path.open("wb") as stream:
        stream.truncate(MAX_UPLOAD_BYTES + 1)
    receiver = UploadReceiver()
    expected = LTValidationError if surface == "sdk" else LabTrackerAPIValidationError
    with pytest.raises(expected, match="over the"):
        _upload(surface, receiver, path)
    assert receiver.requests == []


@pytest.mark.parametrize("surface", ["sdk", "mcp"])
def test_upload_streams_complete_file_on_both_attempts(tmp_path: Path, surface) -> None:
    route = "/notes/upload-file" if surface == "sdk" else f"/visualizations/{VIZ_ID}/file"
    path = tmp_path / "evidence.bin"
    peaks = []
    for size in (256 * 1024, 12 * MIB):
        data = random.Random(size).randbytes(size)
        path.write_bytes(data)
        expected = (route, size, hashlib.sha256(data).digest())
        del data
        receiver = UploadReceiver()

        tracing = tracemalloc.is_tracing()
        if not tracing:
            tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            before, _ = tracemalloc.get_traced_memory()
            _upload(surface, receiver, path)
            _, peak = tracemalloc.get_traced_memory()
            peaks.append(peak - before)
        finally:
            if not tracing:
                tracemalloc.stop()
        assert receiver.received == [expected, expected]

    # Allow several MiB of allocator and multipart overhead, well below a full copy.
    assert peaks[1] < peaks[0] + 4 * MIB


@pytest.mark.parametrize("surface", ["sdk", "mcp"])
@pytest.mark.parametrize("rewrite", ["replace", "in-place"])
def test_retry_sends_the_original_even_if_the_plot_is_regenerated(tmp_path, surface, rewrite):
    path = tmp_path / "plot.png"
    path.write_bytes(b"plot 1")

    class RegeneratingReceiver(UploadReceiver):
        def handle_request(self, request):
            response = super().handle_request(request)
            if response.status_code == 401:
                if rewrite == "replace":
                    replacement = tmp_path / "new.png"
                    replacement.write_bytes(b"plot 2")
                    replacement.replace(path)
                else:
                    path.write_bytes(b"plot 2")
            return response

    receiver = RegeneratingReceiver()
    _upload(surface, receiver, path)
    assert path.read_bytes() == b"plot 2"
    first, second = receiver.received
    assert first[2] == hashlib.sha256(b"plot 1").digest()
    assert second == first
