import hashlib
import json
import os
from pathlib import Path

import pytest

from lab_tracker.errors import NotFoundError, ValidationError
from lab_tracker.file_storage import (
    LAB_TRACKER_FILE_STORAGE_PATH_ENV,
    LocalFileStorageBackend,
)


def test_local_file_storage_backend_store_retrieve_delete(tmp_path):
    backend = LocalFileStorageBackend(tmp_path)
    content = b"hello-world"

    storage_id = backend.store(content, filename="greeting.txt", content_type="text/plain")

    assert backend.exists(storage_id) is True
    assert backend.retrieve(storage_id) == content

    shard1 = storage_id.hex[:2]
    shard2 = storage_id.hex[2:4]
    data_path = tmp_path / shard1 / shard2 / f"{storage_id.hex}.bin"
    meta_path = tmp_path / shard1 / shard2 / f"{storage_id.hex}.json"

    assert data_path.exists()
    assert meta_path.exists()

    meta = json.loads(meta_path.read_text())
    assert meta["storage_id"] == str(storage_id)
    assert meta["filename"] == "greeting.txt"
    assert meta["content_type"] == "text/plain"
    assert meta["size_bytes"] == len(content)
    assert meta["sha256"] == hashlib.sha256(content).hexdigest()
    assert "created_at" in meta

    backend.delete(storage_id)

    assert backend.exists(storage_id) is False
    assert data_path.exists() is False
    assert meta_path.exists() is False
    with pytest.raises(NotFoundError):
        backend.retrieve(storage_id)
    with pytest.raises(NotFoundError):
        backend.delete(storage_id)


def test_delete_can_finish_after_metadata_removal_failed(tmp_path, monkeypatch):
    backend = LocalFileStorageBackend(tmp_path)
    keep = backend.store(b"keep", filename="keep.txt", content_type="text/plain")
    original_files = {p for p in tmp_path.rglob("*") if p.is_file()}
    remove = backend.store(b"remove", filename="remove.txt", content_type="text/plain")
    unlink = Path.unlink

    def refuse_metadata(path, *args, **kwargs):
        if path.suffix == ".json":
            raise PermissionError("metadata temporarily busy")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse_metadata)
        with pytest.raises(PermissionError):
            backend.delete(remove)

    reopened = LocalFileStorageBackend(tmp_path)
    reopened.delete(remove)
    with pytest.raises(NotFoundError):
        reopened.retrieve(remove)
    assert reopened.retrieve(keep) == b"keep"
    assert {p for p in tmp_path.rglob("*") if p.is_file()} == original_files


def test_local_file_storage_backend_store_stream(tmp_path):
    backend = LocalFileStorageBackend(tmp_path)
    chunks = [b"hello", b"-", b"world"]

    metadata = backend.store_stream(
        chunks,
        filename="stream.txt",
        content_type="text/plain",
    )

    assert backend.exists(metadata.storage_id) is True
    pieces = list(backend.iter_chunks(metadata.storage_id, chunk_size=4))
    assert b"".join(pieces) == b"hello-world"
    assert all(0 < len(piece) <= 4 for piece in pieces)
    for invalid_size in (0, -1):
        with pytest.raises(ValueError):
            list(backend.iter_chunks(metadata.storage_id, chunk_size=invalid_size))
    assert metadata.size_bytes == len(b"hello-world")
    assert metadata.sha256 == hashlib.sha256(b"hello-world").hexdigest()


def test_local_file_storage_backend_cleans_temp_file_after_stream_error(tmp_path):
    backend = LocalFileStorageBackend(tmp_path)

    def failing_chunks():
        yield b"partial"
        raise RuntimeError("stream failed")

    with pytest.raises(RuntimeError, match="stream failed"):
        backend.store_stream(
            failing_chunks(),
            filename="stream.txt",
            content_type="text/plain",
        )

    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


def test_local_file_storage_backend_rejects_oversized_stream_and_cleans_temp_file(
    tmp_path,
):
    backend = LocalFileStorageBackend(tmp_path, max_bytes=5)

    with pytest.raises(ValidationError, match="configured limit"):
        backend.store_stream(
            [b"123", b"456"],
            filename="too-large.bin",
            content_type="application/octet-stream",
        )

    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


def test_failed_metadata_save_preserves_existing_files_and_can_be_retried(tmp_path, monkeypatch):
    backend = LocalFileStorageBackend(tmp_path)
    fields = {"filename": "blob.bin", "content_type": "application/octet-stream"}
    previous = backend.store(b"keep", **fields)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    replace = os.replace

    def disk_full(source, destination):
        if Path(destination).suffix == ".json":
            raise OSError(28, "No space left on device", destination)
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", disk_full)
        with pytest.raises(OSError, match="No space left on device"):
            backend.store_stream([b"payload"], **fields)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    retried = backend.store_stream([b"pay", b"load"], **fields)
    reopened = LocalFileStorageBackend(tmp_path)
    assert reopened.retrieve(previous) == b"keep"
    assert reopened.retrieve(retried.storage_id) == b"payload"


def test_local_file_storage_backend_uses_env_var_default(tmp_path, monkeypatch):
    monkeypatch.setenv(LAB_TRACKER_FILE_STORAGE_PATH_ENV, str(tmp_path))
    backend = LocalFileStorageBackend()
    assert backend.base_path == tmp_path
    storage_id = backend.store(
        b"env-test",
        filename="a.bin",
        content_type="application/octet-stream",
    )
    assert backend.exists(storage_id) is True


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("", "text/plain"),
        ("  ", "text/plain"),
        ("file.txt", ""),
        ("file.txt", "  "),
    ],
)
def test_local_file_storage_backend_validates_required_fields(tmp_path, filename, content_type):
    backend = LocalFileStorageBackend(tmp_path)
    with pytest.raises(ValidationError):
        backend.store(b"x", filename=filename, content_type=content_type)



def test_local_file_storage_backend_expands_home_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    backend = LocalFileStorageBackend("~/file_storage")
    assert backend.base_path == tmp_path / "file_storage"
