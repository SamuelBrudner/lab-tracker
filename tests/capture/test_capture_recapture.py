"""Re-capturing under the same capture id coalesces against the real server.

The server refuses a capture-id replay whose fields differ (every capture
stamps a fresh observed-at time), so the client must find the note that id
already made and coalesce into it rather than report a failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import lab_tracker_client.figure as figure_module
from lab_tracker_client import LabTracker, autotrack, capture, savefig, session_context, watch
from lab_tracker_client.figure import _reset_figure_capture_state_for_tests, capture_figure_bytes
from tests.support.capture import download_note, in_process_tracker
from tests.support.multipart import multipart_fields
from tests.support.notebook import FakeFigure, FakeShell, plotting_cell

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for key in (
        "LAB_TRACKER_PROJECT_ID",
        "LAB_TRACKER_SESSION_ID",
        "LAB_TRACKER_WATCH_OUTBOX",
        "LAB_TRACKER_WATCH_CONFIG",
        "LAB_TRACKER_CAPTURE_OUTBOX",
        "LAB_TRACKER_SESSION_CONTEXT",
        "LAB_TRACKER_AUTOTRACK",
        "JPY_SESSION_NAME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "config"))
    _reset_figure_capture_state_for_tests()
    yield
    _reset_figure_capture_state_for_tests()


def _project(client: TestClient, headers: dict[str, str], name: str) -> str:
    response = client.post("/projects", json={"name": name}, headers=headers)
    return str(response.json()["data"]["project_id"])


def _notes(client: TestClient, headers: dict[str, str], project_id: str) -> list[dict[str, Any]]:
    response = client.get("/notes", params={"project_id": project_id}, headers=headers)
    return list(response.json()["data"])


def test_resaving_a_path_coalesces_into_its_first_note(
    client: TestClient, admin_auth_headers: dict[str, str], tmp_path: Path
) -> None:
    project_id = _project(client, admin_auth_headers, "resave")
    target = tmp_path / "plot.png"
    with in_process_tracker(client, admin_auth_headers, project_id) as lt:
        first = savefig(FakeFigure(PNG), target, client=lt, project_id=project_id)
        second = savefig(FakeFigure(PNG), target, client=lt, project_id=project_id)
        # A new process knows nothing of the first note and must look it up.
        figure_module._CAPTURE_NOTE_IDS.clear()
        third = savefig(FakeFigure(PNG + b"1"), target, client=lt, project_id=project_id)

    assert first.action == "imported"
    assert (second.action, second.stale_review_bytes, second.errors) == ("coalesced", False, [])
    assert (third.action, third.stale_review_bytes, third.errors) == ("coalesced", True, [])
    notes = _notes(client, admin_auth_headers, project_id)
    assert len(notes) == 1
    assert first.note is not None and third.note is not None
    assert notes[0]["note_id"] == first.note["note_id"] == third.note["note_id"]
    metadata = notes[0]["metadata"]
    assert str(metadata["figure_review_bytes_stale"]) == "True"  # stored as text
    assert metadata["figure_content_hash_current"] == third.content_hash
    assert metadata["evidence_content_hash"] == first.content_hash  # first bytes stay


def test_reverting_a_figure_clears_the_stale_warning(client, admin_auth_headers, tmp_path):
    project = _project(client, admin_auth_headers, "revert")
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        for data in (PNG, PNG + b"edited", PNG):
            savefig(FakeFigure(data), tmp_path / "plot.png", client=lt)
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == PNG
    assert note["metadata"]["figure_content_hash_current"] == hashlib.sha256(PNG).hexdigest()
    assert str(note["metadata"]["figure_review_bytes_stale"]).lower() == "false"


def test_distinct_figures_outside_the_working_folder_have_separate_notes(
    client, admin_auth_headers, tmp_path, monkeypatch
):
    project = _project(client, admin_auth_headers, "outside")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    monkeypatch.chdir(scripts)
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        for label in ("one", "two", "one"):
            path = tmp_path / label / "plot.png"
            path.parent.mkdir(exist_ok=True)
            savefig(FakeFigure(PNG + label.encode()), path, client=lt)
    notes = _notes(client, admin_auth_headers, project)
    assert sorted(download_note(client, admin_auth_headers, n) for n in notes) == [
        PNG + b"one",
        PNG + b"two",
    ]


def test_capture_matches_each_pattern_in_an_iterator(client, admin_auth_headers, tmp_path):
    project = _project(client, admin_auth_headers, "iterator")
    with (
        in_process_tracker(client, admin_auth_headers, project) as lt,
        capture(tmp_path, patterns=iter(["*.csv", "*.txt"]), kind="table", client=lt),
    ):
        (tmp_path / "numbers.csv").write_bytes(b"1,2")
        (tmp_path / "notes.txt").write_bytes(b"notes")
        (tmp_path / "ignored.log").write_bytes(b"ignored")
    notes = _notes(client, admin_auth_headers, project)
    assert sorted(download_note(client, admin_auth_headers, n) for n in notes) == [b"1,2", b"notes"]


def test_capture_only_downloads_files_below_the_selected_root(client, admin_auth_headers, tmp_path):
    project = _project(client, admin_auth_headers, "local only")
    root = tmp_path / "reports"
    root.mkdir()
    archive = tmp_path / "archive"
    archive.mkdir()
    outside = archive / "other.csv"
    outside.write_bytes(b"outside")
    with (
        in_process_tracker(client, admin_auth_headers, project) as lt,
        capture(root, patterns=["*.csv", "linked/*.csv"], kind="table", client=lt),
    ):
        (root / "results.csv").write_bytes(b"inside")
        try:
            (root / "alias.csv").symlink_to(outside)
            (root / "linked").symlink_to(archive, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable")
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == b"inside"
    assert note["metadata"]["evidence_source_uri"] == (root / "results.csv").as_uri()


def test_capture_keeps_each_folders_history_for_the_same_relative_name(
    client, admin_auth_headers, tmp_path
):
    project = _project(client, admin_auth_headers, "separate roots")
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        for folder, content in (("one", b"original"), ("two", b"other"), ("one", b"revision")):
            root = tmp_path / folder
            root.mkdir(exist_ok=True)
            with capture(root, patterns=["*.csv"], kind="table", client=lt):
                (root / "results.csv").write_bytes(content)
    notes = _notes(client, admin_auth_headers, project)
    assert len(notes) == 2
    by_source = {n["metadata"]["evidence_source_uri"]: n for n in notes}
    first, second = [by_source[(tmp_path / key / "results.csv").as_uri()] for key in ("one", "two")]
    assert download_note(client, admin_auth_headers, first) == b"original"
    assert download_note(client, admin_auth_headers, second) == b"other"
    expected_hash = hashlib.sha256(b"revision").hexdigest()
    assert first["metadata"]["table_content_hash_current"] == expected_hash


@pytest.mark.parametrize("prefix", ["", "shared"])
def test_explicit_capture_prefix_preserves_history_across_moves(
    client, admin_auth_headers, tmp_path, prefix
):
    project = _project(client, admin_auth_headers, "shared history")
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        for label in ("original", "moved"):
            root = tmp_path / label
            root.mkdir()
            with capture(root, patterns=["*.csv"], kind="table", client=lt, logical_prefix=prefix):
                (root / "result.csv").write_text(label)
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == b"original"
    assert note["metadata"]["table_content_hash_current"] == hashlib.sha256(b"moved").hexdigest()


@pytest.mark.parametrize("atomic", [False, True], ids=["copy", "same-size-swap"])
def test_capture_keeps_a_replacement_with_the_same_modification_time(
    client, admin_auth_headers, tmp_path, atomic
):
    project = _project(client, admin_auth_headers, "replacement")
    root = tmp_path / "reports"
    root.mkdir()
    changed = root / "result.csv"
    unchanged = root / "unchanged.csv"
    replacement = tmp_path / "replacement.csv"
    changed.write_bytes(b"old")
    unchanged.write_bytes(b"same")
    updated = b"new" if atomic else b"longer replacement"
    replacement.write_bytes(updated)
    for path in (changed, replacement):
        os.utime(path, (1700000000, 1700000000))
    with (
        in_process_tracker(client, admin_auth_headers, project) as lt,
        capture(root, patterns=["*.csv"], kind="table", client=lt),
    ):
        if atomic:
            replacement.replace(changed)
        else:
            shutil.copy2(replacement, changed)
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == updated


def test_offline_save_cannot_borrow_the_saved_project_of_another_server(
    client, admin_auth_headers, tmp_path, monkeypatch
):
    old = _project(client, admin_auth_headers, "profile")
    selected = _project(client, admin_auth_headers, "selected")
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "config.json").write_text(
        json.dumps({"base_url": "https://one.invalid", "default_project_id": old})
    )
    monkeypatch.setenv("LAB_TRACKER_BASE_URL", "https://two.invalid")
    monkeypatch.setenv("LAB_TRACKER_ACCESS_TOKEN", "offline-test")
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("LAB_TRACKER_WATCH_OUTBOX", str(outbox))

    def offline(request):
        raise httpx.ConnectError("offline", request=request)

    assert savefig(FakeFigure(PNG), "before.png").action == "skipped"
    with LabTracker(
        base_url="https://two.invalid", transport=httpx.MockTransport(offline)
    ) as disconnected:
        queued = savefig(FakeFigure(PNG), "bound.png", client=disconnected, project_id=selected)
        assert queued.action == "queued"
    assert savefig(FakeFigure(PNG), "after.png").action == "skipped"
    with in_process_tracker(client, admin_auth_headers, selected) as lt:
        assert not watch.sync_outbox_path(lt, outbox)["errors"]
    [note] = _notes(client, admin_auth_headers, selected)
    assert download_note(client, admin_auth_headers, note) == PNG
    assert _notes(client, admin_auth_headers, old) == []


def _display(lt, data):
    return capture_figure_bytes(
        data,
        filename="cell.png",
        anchor=Path.cwd(),
        source_uri=(Path.cwd() / "analysis.ipynb").as_uri() + "#cell-1",
        logical_id="analysis/cell-1",
        client=lt,
    )


def _queue_display(lt, data):
    def offline(request):
        raise httpx.ConnectError("offline", request=request)

    with LabTracker(
        base_url="http://offline.invalid",
        default_project_id=lt.default_project_id,
        transport=httpx.MockTransport(offline),
    ) as unavailable:
        queued = _display(unavailable, data)
    assert queued.action == "queued"
    return Path(queued.queued_event).parent


def _display_offline_and_sync(lt, data):
    outbox = _queue_display(lt, data)
    for _ in range(2):
        assert not watch.sync_outbox_path(lt, outbox)["errors"]


@pytest.mark.parametrize("offline", [False, True], ids=["live", "queued"])
@pytest.mark.parametrize(
    "damage",
    [
        {"client_capture_id": "another-figure"},
        {"metadata": {"evidence_source_external_id": "another-file"}},
        {"metadata": {"evidence_content_hash": "f" * 64}},
        {"note_id": None},
        {"project_id": "another-project"},
    ],
    ids=["wrong-capture", "wrong-file", "wrong-content", "no-note", "wrong-project"],
)
def test_figure_retry_confirms_the_original_image_after_an_unusable_receipt(
    client, admin_auth_headers, damage, offline
):
    project = _project(client, admin_auth_headers, "Interrupted delivery")

    def damaged_response(request):
        response = client.send(request)
        if request.url.path == "/notes/upload-file" and response.status_code == 201:
            return httpx.Response(201, json={"data": {**response.json()["data"], **damage}})
        return response

    with (
        in_process_tracker(client, admin_auth_headers, project) as connected,
        in_process_tracker(
            client, admin_auth_headers, project, transport=httpx.MockTransport(damaged_response)
        ) as interrupted,
    ):
        if offline:
            outbox = _queue_display(connected, PNG)
            assert watch.sync_outbox_path(interrupted, outbox)["errors"]
            [event] = watch.outbox_status(outbox)["events"]
            assert event["sync_status"] == "failed" and event["note_id"] is None
        else:
            result = _display(interrupted, PNG)
            assert result.action == "failed" and result.errors
            assert result.note is None
        [saved] = _notes(client, admin_auth_headers, project)
        if offline:
            assert not watch.sync_outbox_path(connected, outbox)["errors"]
            [event] = watch.outbox_status(outbox)["events"]
            assert event["sync_status"] == "synced"
            confirmed_id = event["note_id"]
        else:
            retry = _display(connected, PNG)
            assert retry.action == "coalesced"
            confirmed_id = retry.note["note_id"]
    [note] = _notes(client, admin_auth_headers, project)
    assert confirmed_id == saved["note_id"] == note["note_id"]
    assert download_note(client, admin_auth_headers, note) == PNG


def test_recapture_does_not_apply_edits_to_the_same_notebook_cell_in_another_project(
    client, admin_auth_headers
):
    old, new = [_project(client, admin_auth_headers, name) for name in ("Old", "New")]
    with (
        in_process_tracker(client, admin_auth_headers, old) as previous,
        in_process_tracker(client, admin_auth_headers, new) as current,
    ):
        _display(previous, PNG + b"old")
        _display(current, PNG)
        [other] = _notes(client, admin_auth_headers, old)
        [original] = _notes(client, admin_auth_headers, new)
        assert other["client_capture_id"] == original["client_capture_id"]

        def stale_lookup(request):
            if request.method == "GET" and request.url.path == "/notes":
                return httpx.Response(200, json={"data": [other]})
            if request.method == "GET" and request.url.path == f"/notes/{original['note_id']}":
                return httpx.Response(200, json={"data": other})
            return client.send(request)

        with in_process_tracker(
            client, admin_auth_headers, new, transport=httpx.MockTransport(stale_lookup)
        ) as stale:
            _display(stale, PNG + b"updated")
        assert _notes(client, admin_auth_headers, old) == [other]
        confirmed = _display(current, PNG + b"updated")
        assert confirmed.note["note_id"] == original["note_id"]
        [updated] = _notes(client, admin_auth_headers, new)
        assert updated["metadata"]["figure_content_hash_current"] == confirmed.content_hash
        assert download_note(client, admin_auth_headers, updated) == PNG


@pytest.mark.parametrize("status", ["staged", "committed"])
def test_revised_figure_retry_returns_the_right_note_after_a_stale_reply(
    client, admin_auth_headers, status
):
    project = _project(client, admin_auth_headers, "Changed figure")
    changed = PNG + b"edited"
    with in_process_tracker(client, admin_auth_headers, project) as connected:
        first = _display(connected, PNG).note
        if status == "committed":
            _curate(client, admin_auth_headers, first.id, status)

        def stale_update(request):
            response = client.send(request)
            if request.method == "PATCH" and response.status_code == 200:
                data = {
                    **response.json()["data"],
                    "note_id": "ab973473-8c5e-4c40-8577-4dc8034d03b3",
                }
                return httpx.Response(200, json={"data": data})
            if request.url.path == "/notes/upload-file" and response.status_code == 201:
                return httpx.Response(201, json={"data": first})
            return response

        with in_process_tracker(
            client, admin_auth_headers, project, transport=httpx.MockTransport(stale_update)
        ) as interrupted:
            result = _display(interrupted, changed)
            assert result.action == "failed" and result.note is None

        retry = _display(connected, changed)
        notes = _notes(client, admin_auth_headers, project)
        [saved] = [n for n in notes if n["status"] == "staged"]
        assert saved["note_id"] == retry.note.id
        assert (
            saved["metadata"]["figure_content_hash_current"] == hashlib.sha256(changed).hexdigest()
        )
        if status == "committed":
            assert saved["note_id"] != first.id
            assert download_note(client, admin_auth_headers, saved) == changed
        else:
            assert saved["note_id"] == first.id
            assert download_note(client, admin_auth_headers, saved) == PNG


@pytest.mark.parametrize("status", [202, 307])
@pytest.mark.parametrize("resave", [False, True], ids=["upload", "update"])
def test_unfinished_figure_write_keeps_the_offline_image_retryable(
    client, admin_auth_headers, status, resave
):
    project = _project(client, admin_auth_headers, "Offline report")
    with in_process_tracker(client, admin_auth_headers, project) as connected:
        if resave:
            _display(connected, PNG)
        before = _notes(client, admin_auth_headers, project)
        changed = PNG + b"new"
        outbox = _queue_display(connected, changed)

        def unfinished(request):
            if request.method == ("PATCH" if resave else "POST"):
                # A provisional note number or the earlier saved note can
                # accompany a pending response. No bytes were written yet.
                receipt = before[0] if resave else {"note_id": "pending", "project_id": project}
                return httpx.Response(status, json={"data": receipt})
            return client.send(request)

        with in_process_tracker(
            client, admin_auth_headers, project, transport=httpx.MockTransport(unfinished)
        ) as interrupted:
            assert watch.sync_outbox_path(interrupted, outbox)["errors"]
        assert _notes(client, admin_auth_headers, project) == before
        assert watch.outbox_status(outbox)["failed"] == 1
        assert not watch.sync_outbox_path(connected, outbox)["errors"]
        [note] = _notes(client, admin_auth_headers, project)
        [event] = watch.outbox_status(outbox)["events"]
        assert event["note_id"] == note["note_id"]
        assert (
            note["metadata"]["figure_content_hash_current"] == hashlib.sha256(changed).hexdigest()
        )
        assert download_note(client, admin_auth_headers, note) == (PNG if resave else changed)


@pytest.mark.parametrize("latest", [PNG, PNG + b"newest"])
def test_delayed_offline_edit_cannot_replace_newer_display_state(
    client, admin_auth_headers, latest
):
    project = _project(client, admin_auth_headers, "out-of-order")
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        _display(lt, PNG)
        outbox = _queue_display(lt, PNG + b"older edit")
        assert _display(lt, latest).action == "coalesced"
        for _ in range(2):
            assert not watch.sync_outbox_path(lt, outbox)["errors"]
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == PNG
    fields = note["metadata"]
    assert fields["figure_content_hash_current"] == hashlib.sha256(latest).hexdigest()
    assert str(fields["figure_review_bytes_stale"]).lower() == str(latest != PNG).lower()


@pytest.mark.parametrize("previous_client", [False, True])
def test_large_offline_display_uploads_a_pointer_with_the_original_digest(
    client, admin_auth_headers, tmp_path, previous_client
):
    # A valid 850x850 RGB PNG with uncompressed pixels exceeds the 2 MB cap.
    def chunk(name, data):
        return (
            struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
        )

    original = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 850, 850, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(850 * (1 + 3 * 850)), level=0))
        + chunk(b"IEND", b"")
    )
    project = _project(client, admin_auth_headers, "oversized")
    digest = hashlib.sha256(original).hexdigest()
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        if previous_client:
            # An old outbox can still hold a full image with no preview.
            image = tmp_path / "cell.png"
            image.write_bytes(original)
            event = watch.make_event(
                capture_id="figure:cell",
                capture_kind="figure",
                adapter="lab-tracker-client-figure",
                sink="staged-note",
                source={
                    "provider": "local-figure",
                    "uri": image.as_uri(),
                    "path": str(image),
                    "content_hash": digest,
                    "size_bytes": len(original),
                },
                context={"project_id": project},
                payload={"title": image.name, "client_capture_id": "figure:cell"},
            )
            outbox = tmp_path / "outbox"
            watch.write_event(event, outbox)
            assert not watch.sync_outbox_path(lt, outbox)["errors"]
        else:
            _display_offline_and_sync(lt, original)
    [note] = _notes(client, admin_auth_headers, project)
    pointer = download_note(client, admin_auth_headers, note)
    assert len(pointer) <= 2_000_000 < len(original)
    assert digest.encode() in pointer
    assert note["metadata"]["evidence_content_hash"] == digest


@pytest.mark.parametrize("status", ["committed", "archived"])
def test_offline_display_delivers_a_staged_revision_once(client, admin_auth_headers, status):
    project = _project(client, admin_auth_headers, "reconnect")
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        initial = _display(lt, PNG)
        _curate(client, admin_auth_headers, initial.note.id, status)
        changed = PNG + b"edited"
        _display_offline_and_sync(lt, changed)
        _display(lt, changed)
    notes = _notes(client, admin_auth_headers, project)
    assert len(notes) == 2
    assert {n["status"]: download_note(client, admin_auth_headers, n) for n in notes} == {
        status: PNG,
        "staged": changed,
    }
    [revision] = [n for n in notes if n["status"] == "staged"]
    assert revision["metadata"]["supersedes_capture_note_id"] == initial.note.id


def test_rerunning_a_notebook_cell_coalesces_its_displayed_figure(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch,
    ipython: FakeShell,
) -> None:
    checkout = tmp_path / "analysis"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)  # noqa: S603, S607
    project_id = _project(client, admin_auth_headers, "notebook")
    (checkout / "lt_ids.json").write_text(json.dumps({"project_id": project_id}))
    monkeypatch.setenv("JPY_SESSION_NAME", str(checkout / "nb.ipynb"))
    note_ids = set()
    with in_process_tracker(client, admin_auth_headers, project_id) as lt:
        assert autotrack(client=lt) is True
        for png in (PNG, PNG, PNG + b"-edited"):
            ipython.run_cell("plt.plot(x)", plotting_cell([FakeFigure(png)]))
            [note] = _notes(client, admin_auth_headers, project_id)
            note_ids.add(note["note_id"])
            assert download_note(client, admin_auth_headers, note) == PNG
            metadata = note["metadata"]
            assert metadata["figure_content_hash_current"] == hashlib.sha256(png).hexdigest()
            assert str(metadata["figure_review_bytes_stale"]) == str(png != PNG)
    assert len(note_ids) == 1


def test_bytes_captures_with_distinct_logical_ids_stay_distinct(
    client: TestClient, admin_auth_headers: dict[str, str], tmp_path: Path
) -> None:
    project_id = _project(client, admin_auth_headers, "distinct")
    with in_process_tracker(client, admin_auth_headers, project_id) as lt:
        for index in (1, 2, 1):
            result = capture_figure_bytes(
                PNG,
                filename=f"fig{index}.png",
                anchor=tmp_path,
                source_uri=f"{tmp_path.as_uri()}#display=cell-a/figure-{index}",
                logical_id=f"display/nb/cell-a/figure-{index}",
                client=lt,
                project_id=project_id,
            )
            assert result.action in {"imported", "coalesced"}
    assert len(_notes(client, admin_auth_headers, project_id)) == 2


class _Recording(httpx.BaseTransport):
    """Delegates to the app while recording every request's method and path."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner
        self.requests: list[tuple[str, str]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        return self.inner.handle_request(request)


def _curate(client: TestClient, headers: dict[str, str], note_id: str, curation: str) -> None:
    if curation == "committed":
        response = client.patch(f"/notes/{note_id}", json={"status": "committed"}, headers=headers)
    else:
        response = client.post(f"/notes/{note_id}/archive", json={}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == curation


@pytest.mark.parametrize("curation", ["committed", "archived"])
def test_a_curated_note_is_never_rewritten_by_a_capture(
    client: TestClient, admin_auth_headers: dict[str, str], tmp_path: Path, curation: str
) -> None:
    """A person's commit or archive is final for automatic capture: unchanged
    bytes coalesce with no write, and new bytes become a new staged note that
    names the curated one, which stays exactly as the person left it."""

    project_id = _project(client, admin_auth_headers, f"curated-{curation}")
    target = tmp_path / "plot.png"
    recorder = _Recording(client._transport)
    with in_process_tracker(client, admin_auth_headers, project_id, transport=recorder) as lt:
        first = savefig(FakeFigure(PNG), target, client=lt, project_id=project_id)
        assert first.note is not None
        curated_id = str(first.note["note_id"])
        _curate(client, admin_auth_headers, curated_id, curation)
        before = client.get(f"/notes/{curated_id}", headers=admin_auth_headers).json()["data"]
        recorder.requests.clear()

        unchanged = savefig(FakeFigure(PNG), target, client=lt, project_id=project_id)
        figure_module._CAPTURE_NOTE_IDS.clear()  # a new process looks the note up
        changed = savefig(FakeFigure(PNG + b"new"), target, client=lt, project_id=project_id)
        again = savefig(FakeFigure(PNG + b"new"), target, client=lt, project_id=project_id)

    assert (unchanged.action, unchanged.errors) == ("coalesced", [])
    assert unchanged.note is not None and str(unchanged.note["note_id"]) == curated_id
    assert (changed.action, changed.reason, changed.errors) == (
        "imported",
        figure_module.CAPTURE_REVISION_REASON,
        [],
    )
    assert changed.client_capture_id == f"figure:plot.png:{changed.content_hash[:12]}"
    assert (again.action, again.errors) == ("coalesced", [])
    assert changed.note is not None and again.note is not None
    assert again.note["note_id"] == changed.note["note_id"] != curated_id
    # The capture never wrote the curated note.
    assert not [request for request in recorder.requests if request[0] == "PATCH"]
    after = client.get(f"/notes/{curated_id}", headers=admin_auth_headers).json()["data"]
    assert after == before
    notes = {note["note_id"]: note for note in _notes(client, admin_auth_headers, project_id)}
    assert set(notes) == {curated_id, changed.note["note_id"]}
    revision = notes[changed.note["note_id"]]
    assert revision["status"] == "staged"
    assert revision["client_capture_id"] == changed.client_capture_id
    assert revision["metadata"]["supersedes_capture_note_id"] == curated_id
    assert revision["metadata"]["supersedes_capture_note_status"] == curation
    assert revision["metadata"]["evidence_content_hash"] == changed.content_hash


def test_a_replayed_curated_note_is_left_alone_on_the_200_path(tmp_path: Path) -> None:
    """The exact-replay answer (200) for a committed note takes the same rule."""

    import hashlib

    requests: list[tuple[str, str, str]] = []
    old_hash = hashlib.sha256(PNG).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        capture_id = ""
        if request.headers.get("content-type", "").startswith("multipart/"):
            capture_id = multipart_fields(request).get("client_capture_id", "")
        requests.append((request.method, request.url.path, capture_id))
        if request.method == "POST" and capture_id == "figure:plot.png":
            curated = {
                "note_id": "note-curated",
                "status": "committed",
                "client_capture_id": capture_id,
                "metadata": {"evidence_content_hash": old_hash},
            }
            return httpx.Response(200, json={"data": curated})
        if request.method == "POST":
            return httpx.Response(
                201, json={"data": {"note_id": "note-revision", "status": "staged"}}
            )
        return httpx.Response(500, json={"error": {"message": "unexpected"}})

    with LabTracker(
        base_url="http://testserver",
        default_project_id="project-1",
        transport=httpx.MockTransport(handler),
    ) as lt:
        unchanged = savefig(FakeFigure(PNG), tmp_path / "plot.png", client=lt)
        changed = savefig(FakeFigure(PNG + b"new"), tmp_path / "plot.png", client=lt)

    assert unchanged.action == "coalesced"
    assert changed.action == "imported"
    assert changed.reason == figure_module.CAPTURE_REVISION_REASON
    assert [request[0] for request in requests] == ["POST", "POST", "POST"]
    assert requests[2][2] == f"figure:plot.png:{changed.content_hash[:12]}"
    assert changed.metadata["supersedes_capture_note_id"] == "note-curated"


def test_repeated_offline_save_after_an_online_edit_clears_stale_warning(
    client, admin_auth_headers
):
    project = _project(client, admin_auth_headers, "offline-revert")
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        _display_offline_and_sync(lt, PNG)
        assert _display(lt, PNG + b"edited").action == "coalesced"
        [before] = _notes(client, admin_auth_headers, project)
        assert str(before["metadata"]["figure_review_bytes_stale"]).lower() == "true"
        _display_offline_and_sync(lt, PNG)
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == PNG
    assert note["metadata"]["figure_content_hash_current"] == hashlib.sha256(PNG).hexdigest()
    assert str(note["metadata"]["figure_review_bytes_stale"]).lower() == "false"


def test_edit_in_another_session_keeps_the_review_images_session_label(client, admin_auth_headers):
    project = _project(client, admin_auth_headers, "session-change")
    sessions = [
        client.post(
            "/sessions",
            json={"project_id": project, "session_type": "operational"},
            headers=admin_auth_headers,
        ).json()["data"]["session_id"]
        for _ in range(2)
    ]
    with in_process_tracker(client, admin_auth_headers, project) as lt:
        session_context.set_active_session(sessions[0], client=lt)
        _display(lt, PNG)
        session_context.set_active_session(sessions[1], client=lt)
        _display(lt, PNG + b"edited")
    [note] = _notes(client, admin_auth_headers, project)
    assert download_note(client, admin_auth_headers, note) == PNG
    assert note["metadata"]["capture_session_id"] == sessions[0]
    assert sessions[0] in json.dumps(note["targets"])
