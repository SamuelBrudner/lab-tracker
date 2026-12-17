"""Exercise folder imports through the CLI and inspect the notes the app saved."""

from __future__ import annotations

import json

import httpx
import pytest

from lab_tracker_client import cli
from tests.support.capture import cli_tracker, download_note
from tests.support.multipart import multipart_fields


@pytest.fixture
def importer(client, admin_auth_headers, monkeypatch, capsys):
    with cli_tracker(client, admin_auth_headers, monkeypatch) as tracker:
        project = tracker.get_or_create_project(name="Import").id

        def run(root, *options):
            cli.main(["import-folder", "--project", project, "--root", str(root), *options])
            return json.loads(capsys.readouterr().out)

        def saved_notes():
            notes = tracker.list_notes()
            assert all(note["project_id"] == project for note in notes)
            return notes

        yield run, saved_notes


def test_import_folder_filters_limit_and_dry_run(importer, tmp_path):
    run, saved_notes = importer
    root = tmp_path / "inbox"
    root.mkdir()
    first = root / "a.txt"
    first.write_text("alpha")
    (root / "ignored.txt").write_text("ignore")
    (root / "not-selected.csv").write_text("other")
    nested = root / "sub"
    nested.mkdir()
    second = nested / "b.md"
    second.write_text("bravo")

    filters = ("--include", "*.txt", "--include", "sub/*.md", "--exclude", "ignored.*")
    preview = run(root, *filters, "--dry-run")
    assert [row["source_uri"] for row in preview["skipped"]] == [first.as_uri(), second.as_uri()]
    limited = run(root, *filters, "--limit", "1", "--dry-run")
    assert limited["matched"] == 2
    assert limited["processed"] == 1
    assert limited["imported"] == limited["errors"] == []
    [skipped] = limited["skipped"]
    assert skipped["reason"] == "dry_run"
    assert skipped["source_uri"] == first.as_uri()
    assert saved_notes() == []


def test_import_preview_and_upload_exclude_a_matching_file(
    importer, client, admin_auth_headers, tmp_path
):
    run, saved_notes = importer
    root = tmp_path / "inbox"
    root.mkdir()
    selected = root / "data.csv"
    selected.write_bytes(b"count\n3")
    (root / "private.csv").write_bytes(b"excluded")

    filters = ("--include", "*.csv", "--exclude", "private.csv")
    preview = run(root, *filters, "--dry-run")
    assert [row["source_uri"] for row in preview["skipped"]] == [selected.as_uri()]
    assert saved_notes() == []

    summary = run(root, *filters)
    assert summary["matched"] == summary["processed"] == 1
    assert summary["skipped"] == summary["errors"] == []
    [imported] = summary["imported"]
    [note] = saved_notes()
    assert note.id == imported["note_id"]
    assert note["status"] == "staged"
    assert note["metadata"]["evidence_source_provider"] == "local-folder"
    assert note["metadata"]["evidence_source_uri"] == imported["source_uri"] == selected.as_uri()
    assert download_note(client, admin_auth_headers, note) == selected.read_bytes()


def test_import_folder_skips_symlinked_files(importer, client, admin_auth_headers, tmp_path):
    run, saved_notes = importer
    root = tmp_path / "inbox"
    root.mkdir()
    selected = root / "capture.md"
    selected.write_bytes(b"capture text")
    private = tmp_path / "outside-secret.txt"
    private.write_bytes(b"secret text")
    try:
        (root / "linked-secret.txt").symlink_to(private)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    summary = run(root)
    assert summary["errors"] == []
    assert summary["matched"] == 1
    [note] = saved_notes()
    assert note["metadata"]["evidence_source_uri"] == selected.as_uri()
    assert download_note(client, admin_auth_headers, note) == selected.read_bytes()


def test_import_keeps_identical_files_from_different_roots(importer, tmp_path):
    run, saved_notes = importer
    sources = {}
    for folder in (tmp_path / "run-one", tmp_path / "run-two"):
        folder.mkdir()
        path = folder / "result.csv"
        path.write_bytes(b"count\n12")
        [original] = run(folder)["imported"]
        sources[original["note_id"]] = path.as_uri()
        [retry] = run(folder)["skipped"]
        assert retry["note_id"] == original["note_id"]

    notes = saved_notes()
    assert len(notes) == 2
    assert {n.id: n["metadata"]["evidence_source_uri"] for n in notes} == sources


def test_import_preserves_distinct_file_names_and_skips_both_retries(importer, tmp_path):
    run, saved_notes = importer
    folder = tmp_path / "data"
    folder.mkdir()
    for name in ["run.csv", "run.csv "]:
        (folder / name).write_text("same content")
    if len(list(folder.iterdir())) != 2:
        pytest.skip("The filesystem treats the two names as identical")
    created = run(folder)["imported"]
    reused = run(folder)["skipped"]
    notes = saved_notes()
    assert len(notes) == len(created) == len(reused) == 2
    assert {row["note_id"] for row in reused} == {n.id for n in notes}
    assert len({n["metadata"]["evidence_source_external_id"] for n in notes}) == 2


def test_import_folder_prefetches_notes_once_for_batch_dedupe(
    importer, tmp_path, client, monkeypatch
):
    run, _ = importer
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "duplicate.md").write_text("same content")
    [original] = run(inbox)["imported"]

    requests = []
    forward = client._transport.handle_request

    def observe(request):
        requests.append((request.method, request.url.path))
        return forward(request)

    monkeypatch.setattr(client._transport, "handle_request", observe)
    (inbox / "new.md").write_text("new content")
    summary = run(inbox)
    assert requests.count(("GET", "/notes")) == 1
    [reused] = summary["skipped"]
    [created] = summary["imported"]
    assert reused["note_id"] == original["note_id"]
    assert created["note_id"] != original["note_id"]
    assert created["source_uri"] == (inbox / "new.md").as_uri()


def test_import_folder_main_exits_nonzero_after_error_summary(
    importer, tmp_path, client, admin_auth_headers, monkeypatch, capsys
):
    run, saved_notes = importer
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    failed = inbox / "a.md"
    failed.write_bytes(b"rejected")
    saved = inbox / "b.md"
    saved.write_bytes(b"accepted")
    forward = client._transport.handle_request

    def reject_one_upload(request):
        if request.url.path == "/notes/upload-file":
            metadata = json.loads(multipart_fields(request)["metadata"])
            if metadata["evidence_source_uri"] == failed.as_uri():
                return httpx.Response(400, json={"error": {"message": "invalid sample"}})
        return forward(request)

    monkeypatch.setattr(client._transport, "handle_request", reject_one_upload)
    with pytest.raises(SystemExit) as exc:
        run(inbox)

    assert exc.value.code == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["command"] == "import-folder"
    assert len(summary["errors"]) == 1, summary
    [error] = summary["errors"]
    assert error["path"] == str(failed)
    assert "invalid sample" in error["error"]
    [imported] = summary["imported"]
    [note] = saved_notes()
    assert imported["note_id"] == note.id
    assert download_note(client, admin_auth_headers, note) == saved.read_bytes()
