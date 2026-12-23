"""Receive and retry email from a verified project address."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import timedelta
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.capture_channels.dispatch import run_due_pollers
from lab_tracker.capture_channels.email_capture import capture_token
from lab_tracker.models import utc_now
from tests.capture.channels.helpers import (
    NOW,
    _add_member,
    _configure,
    _notes,
    _person,
    _project,
    _runtime,
)
from tests.support.capture import download_note

AUTH_SECRET = "test-secret"  # what the migrated_sqlite_database_url fixture configures


class FakeImap:
    """An in-memory IMAP server object speaking the imaplib subset the poller uses."""

    def __init__(self, messages: dict[str, bytes], *, capabilities: tuple[str, ...] = ()) -> None:
        self.messages = dict(messages)
        self.flags: dict[str, set[str]] = {uid: set() for uid in messages}
        self.moved: dict[str, str] = {}
        self.capabilities = capabilities
        self.login_args: tuple[str, str] | None = None

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.login_args = (user, password)
        return "OK", [b"logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        command = command.upper()
        if command == "SEARCH":
            unseen = [uid for uid in self.messages if "\\Seen" not in self.flags[uid]]
            return "OK", [" ".join(unseen).encode()]
        if command == "FETCH":
            uid, what = args
            raw = self.messages[uid]
            if what == "(RFC822.SIZE)":
                return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw)})".encode()]
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        if command == "STORE":
            uid, _mode, flags = args
            self.flags[uid].update(flags.strip("()").split())
            return "OK", []
        if command in {"MOVE", "COPY"}:
            uid, folder = args
            self.moved[uid] = folder
            if command == "MOVE":
                del self.messages[uid]
            return "OK", []
        raise AssertionError(f"unexpected IMAP command {command}")

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", []


def _email(
    *,
    sender: str,
    to: str,
    subject: str = "Rig 2 notes",
    body: str = "Fly 12 looks dehydrated.",
    message_id: str | None = None,
    attachments: tuple[tuple[str, str, bytes], ...] = (),
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = message_id or f"<{uuid4().hex}@mail.example.org>"
    message["Date"] = "Mon, 28 Sep 2026 10:00:00 -0400"
    message.set_content(body)
    for filename, content_type, payload in attachments:
        maintype, subtype = content_type.split("/")
        message.add_attachment(payload, maintype=maintype, subtype=subtype, filename=filename)
    return message.as_bytes()


@pytest.fixture()
def email_setup(client: TestClient, admin_auth_headers: dict[str, str]) -> SimpleNamespace:
    alice = _person(client, prefix="alice")
    bob = _person(client, prefix="bob")
    project_id = _project(client, admin_auth_headers, "Email project")
    _add_member(client, admin_auth_headers, project_id, alice, "contributor")
    _add_member(client, admin_auth_headers, project_id, bob, "contributor")
    _configure(
        client,
        email_capture_address="capture@lab.example.org",
        email_capture_imap_host="imap.example.org",
        email_capture_imap_username="capture",
        email_capture_imap_password="imap-password",
        email_capture_processed_folder="Captured",
        capture_user_emails=json.dumps(
            {"alice@lab.example.org": alice.username, "bob@lab.example.org": bob.user_id}
        ),
    )
    alice_address = (
        "capture+"
        + capture_token(AUTH_SECRET, UUID(alice.user_id), UUID(project_id))
        + "@lab.example.org"
    )
    return SimpleNamespace(alice=alice, bob=bob, project_id=project_id, address=alice_address)


def _poll_email(client: TestClient, imap: FakeImap) -> dict[str, Any]:
    runtime = _runtime(client, imap_factory=lambda host, port, timeout: imap, clock=lambda: NOW)
    report = run_due_pollers(runtime, trigger="test", only=["email"], force=True)
    [poller] = report.pollers
    return poller.model_dump()


def test_capture_address_endpoint_returns_the_signed_address(
    client: TestClient, email_setup: SimpleNamespace
) -> None:
    response = client.get(
        f"/projects/{email_setup.project_id}/capture-address", headers=email_setup.alice.headers
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["address"] == email_setup.address
    assert data["accepted_senders"] == ["alice@lab.example.org"]


def test_capture_address_needs_configuration_membership_and_a_person(
    client: TestClient, admin_auth_headers: dict[str, str], email_setup: SimpleNamespace
) -> None:
    outsider = _person(client, prefix="outsider")
    denied = client.get(
        f"/projects/{email_setup.project_id}/capture-address", headers=outsider.headers
    )
    token = client.post(
        "/auth/tokens",
        json={
            "label": "agent",
            "role": "editor",
            "read_only": True,
            "expires_at": (utc_now() + timedelta(days=1)).isoformat(),
        },
        headers=email_setup.alice.headers,
    ).json()["data"]["secret"]
    via_token = client.get(
        f"/projects/{email_setup.project_id}/capture-address",
        headers={"Authorization": f"Bearer {token}"},
    )
    _configure(client, email_capture_address="")
    unconfigured = client.get(
        f"/projects/{email_setup.project_id}/capture-address", headers=email_setup.alice.headers
    )

    assert denied.status_code == 403
    assert via_token.status_code == 403
    assert unconfigured.status_code == 404


def test_email_capture_stages_text_and_attachment_notes_for_the_verified_sender(
    client: TestClient, admin_auth_headers: dict[str, str], email_setup: SimpleNamespace
) -> None:
    images = {
        "plate.png": b"\x89PNG\r\n\x1a\n" + b"0" * 64,
        "detail.png": b"\x89PNG\r\n\x1a\n" + b"1" * 64,
    }
    raw = _email(
        sender="Alice <Alice@Lab.Example.org>",
        to=email_setup.address,
        body="Fly 12 looks dehydrated.\n\nOn Sun, Bob wrote:\n> earlier",
        message_id="<m1@mail.example.org>",
        attachments=(
            ("plate.png", "image/png", images["plate.png"]),
            ("raw.zip", "application/zip", b"PK\x03\x04" + b"z" * 32),
            ("detail.png", "image/png", images["detail.png"]),
        ),
    )
    imap = FakeImap({"7": raw}, capabilities=("IMAP4REV1", "MOVE"))

    report = _poll_email(client, imap)

    assert report["status"] == "ran"
    assert report["counts"]["stored"] == 1
    assert report["counts"]["notes_created"] == 3
    assert imap.login_args == ("capture", "imap-password")
    assert imap.messages == {} and imap.moved == {"7": "Captured"}
    before = _notes(client, admin_auth_headers, email_setup.project_id)
    imap.messages["7"] = raw
    again = _poll_email(client, imap)
    assert again["counts"]["duplicate"] == 1
    notes = _notes(client, admin_auth_headers, email_setup.project_id)
    assert len(notes) == 3
    assert {n["note_id"] for n in notes} == {n["note_id"] for n in before}
    [text] = [n for n in notes if n["raw_asset"] is None]
    assert text["raw_content"].startswith("Rig 2 notes\n\nFly 12 looks dehydrated.")
    assert "earlier" not in text["raw_content"]
    assert "raw.zip (application/zip, 36 bytes, sha256" in text["raw_content"]
    for note in notes:
        assert note["created_by"] == email_setup.alice.user_id
        assert note["status"] == "staged"
        assert note["origin_provider"] == "email"
        assert note["metadata"]["capture_channel"] == "email"
        assert note["metadata"]["email_from"] == "alice@lab.example.org"
    bundle = text["metadata"]["capture_bundle_id"]
    assert bundle and all(n["metadata"]["capture_bundle_id"] == bundle for n in notes)
    assert text["metadata"]["captured_at"] == "2026-09-28T14:00:00+00:00"
    files = {n["raw_asset"]["filename"]: n for n in notes if n["raw_asset"]}
    assert files.keys() == images.keys()
    for name, original in images.items():
        image = files[name]
        assert image["metadata"]["evidence_content_hash"] == hashlib.sha256(original).hexdigest()
        assert download_note(client, admin_auth_headers, image) == original


def test_redelivery_respects_file_notes_after_their_metadata_is_edited(
    client, admin_auth_headers, email_setup
):
    first = b"\x89PNG\r\n\x1a\n" + b"A" * 64
    second = b"\x89PNG\r\n\x1a\n" + b"B" * 64
    raw = _email(
        sender="alice@lab.example.org",
        to=email_setup.address,
        attachments=(("plate.png", "image/png", first), ("plate.png", "image/png", second)),
    )
    _poll_email(client, FakeImap({"1": raw}))
    notes = _notes(client, admin_auth_headers, email_setup.project_id)
    files = [note for note in notes if note["raw_asset"]]
    assert len(files) == 2
    for note in files:
        edited = client.patch(
            f"/notes/{note['note_id']}",
            json={"metadata": {"review_label": "reviewed"}},
            headers=admin_auth_headers,
        )
        assert edited.status_code == 200, edited.text

    repeated = _poll_email(client, FakeImap({"2": raw}))
    assert repeated["counts"]["duplicate"] == 1
    after = _notes(client, admin_auth_headers, email_setup.project_id)
    assert {n["note_id"] for n in after} == {n["note_id"] for n in notes}
    assert sorted(
        download_note(client, admin_auth_headers, n) for n in after if n["raw_asset"]
    ) == [first, second]


def test_redelivery_finds_a_retained_attachment_after_earlier_notes_were_deleted(
    client, admin_auth_headers, email_setup
):
    header = b"\x89PNG\r\n\x1a\n"
    small = header + b"S" * 64
    raw = _email(
        sender="alice@lab.example.org",
        to=email_setup.address,
        attachments=(
            ("plate.png", "image/png", header + b"L" * 300),
            ("plate.png", "image/png", small),
        ),
    )
    _poll_email(client, FakeImap({"1": raw}))
    before = _notes(client, admin_auth_headers, email_setup.project_id)
    assert len(before) == 3
    [retained] = [
        n
        for n in before
        if n["raw_asset"] and download_note(client, admin_auth_headers, n) == small
    ]
    for note in before:
        if note != retained:
            client.delete(
                f"/notes/{note['note_id']}", headers=admin_auth_headers
            ).raise_for_status()

    _configure(client, max_upload_bytes=100)
    _poll_email(client, FakeImap({"2": raw}))
    after = _notes(client, admin_auth_headers, email_setup.project_id)
    assert len(after) == 2
    [file] = [n for n in after if n["raw_asset"]]
    assert file["note_id"] == retained["note_id"]
    assert download_note(client, admin_auth_headers, file) == small


@pytest.mark.parametrize("small_count", [0, 1, 10])
def test_redelivery_keeps_earlier_attachments_when_the_upload_limit_changes(
    client, admin_auth_headers, email_setup, small_count
):
    header = b"\x89PNG\r\n\x1a\n"
    large = header + b"L" * 300
    small = header + b"S" * 64
    raw = _email(
        sender="alice@lab.example.org",
        to=email_setup.address,
        attachments=(("large.png", "image/png", large),)
        + (("small.png", "image/png", small),) * small_count,
    )

    def deliver(limit):
        _configure(client, max_upload_bytes=limit)
        report = _poll_email(client, FakeImap({"7": raw}, capabilities=("MOVE",)))
        assert report["counts"]["failed"] == 0
        return _notes(client, admin_auth_headers, email_setup.project_id)

    before = deliver(100)
    assert len(before) == 1 + small_count
    [text] = [note for note in before if not note["raw_asset"]]
    assert "large.png" in text["raw_content"]
    for limit in (1000, 100, 1000):
        notes = deliver(limit)
        assert {n["note_id"] for n in before} <= {n["note_id"] for n in notes}
    assert all(
        n["metadata"]["capture_bundle_id"] == text["metadata"]["capture_bundle_id"] for n in notes
    )
    assert text["raw_content"] == next(n["raw_content"] for n in notes if not n["raw_asset"])
    downloads = [download_note(client, admin_auth_headers, n) for n in notes if n["raw_asset"]]
    assert sorted(downloads) == sorted(([small] * small_count + [large])[:10])


@pytest.mark.parametrize("reply", ["", "\n\nOn Monday, Alice wrote:\n> previous estimate"])
def test_email_preserves_a_final_measurement(client, admin_auth_headers, email_setup, reply):
    body = "Plates\n>90% viable\n>= 7 replicates"
    raw = _email(sender="alice@lab.example.org", to=email_setup.address, body=body + reply)
    _poll_email(client, FakeImap({"1": raw}))
    [text] = _notes(client, admin_auth_headers, email_setup.project_id)
    assert text["raw_content"] == "Rig 2 notes\n\n" + body


@pytest.mark.parametrize("same_bytes", [False, True])
def test_long_email_keeps_the_overflow_attachment_reference(
    client, admin_auth_headers, email_setup, same_bytes
):
    image = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    last = image if same_bytes else image + b"1"
    raw = _email(
        sender="alice@lab.example.org",
        to=email_setup.address,
        body="Observations " * 800,
        attachments=tuple(("plate.png", "image/png", data) for data in [image] * 10 + [last]),
    )
    for _ in range(2):
        _poll_email(client, FakeImap({"1": raw}))
    notes = _notes(client, admin_auth_headers, email_setup.project_id)
    assert len(notes) == 11
    [text] = [note for note in notes if not note["raw_asset"]]
    assert int(text["metadata"]["email_attachments_pointer_only"]) == 1
    assert len(text["raw_content"]) <= 8_000
    digest = hashlib.sha256(last).hexdigest()
    assert f"plate.png (image/png, {len(last)} bytes, sha256 {digest})" in text["raw_content"]


@pytest.mark.parametrize("failure", ["refused", "disconnect"])
def test_mailbox_filing_retries_without_staging_twice(
    client, admin_auth_headers, email_setup, failure
):
    class Inbox(FakeImap):
        blocked = True

        def uid(self, command, *args):
            if self.blocked and command in {"MOVE", "COPY"}:
                if failure == "disconnect":
                    raise OSError("Disconnected")
                return "NO", [b"Folder unavailable"]
            return super().uid(command, *args)

    raw = _email(sender="alice@lab.example.org", to=email_setup.address)
    imap = Inbox({"1": raw}, capabilities=("MOVE",))
    assert _poll_email(client, imap)["counts"]["failed"] == 1
    [before] = _notes(client, admin_auth_headers, email_setup.project_id)
    assert not imap.moved and "\\Seen" not in imap.flags["1"]
    imap.blocked = False
    assert _poll_email(client, imap)["counts"]["duplicate"] == 1
    assert imap.moved == {"1": "Captured"}
    assert _poll_email(client, imap)["counts"]["examined"] == 0
    [after] = _notes(client, admin_auth_headers, email_setup.project_id)
    assert before["note_id"] == after["note_id"]


@pytest.mark.parametrize(
    ("sender", "to_kind", "reason"),
    [
        ("mallory@evil.example.org", "alice", "rejected_unknown_sender"),
        ("bob@lab.example.org", "alice", "rejected_token_mismatch"),  # spoofed/crossed From
        ("alice@lab.example.org", "garbage", "rejected_token_mismatch"),
        ("alice@lab.example.org", "plain", "rejected_no_capture_address"),
    ],
)
def test_spoofed_or_misaddressed_email_is_rejected_and_marked(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    email_setup: SimpleNamespace,
    sender: str,
    to_kind: str,
    reason: str,
) -> None:
    to = {
        "alice": email_setup.address,
        "garbage": "capture+" + "a" * 20 + "@lab.example.org",
        "plain": "capture@lab.example.org",
    }[to_kind]
    imap = FakeImap({"3": _email(sender=sender, to=to)})

    report = _poll_email(client, imap)

    assert report["counts"]["rejected"] == 1
    assert report["counts"][reason] == 1
    assert "\\Seen" in imap.flags["3"]
    assert _notes(client, admin_auth_headers, email_setup.project_id) == []


def test_email_to_a_project_the_sender_cannot_write_is_rejected(
    client: TestClient, admin_auth_headers: dict[str, str], email_setup: SimpleNamespace
) -> None:
    other_project = _project(client, admin_auth_headers, "Not Alice's")
    address = (
        "capture+"
        + capture_token(AUTH_SECRET, UUID(email_setup.alice.user_id), UUID(other_project))
        + "@lab.example.org"
    )
    imap = FakeImap({"4": _email(sender="alice@lab.example.org", to=address)})

    report = _poll_email(client, imap)

    assert report["counts"]["rejected"] == 1
    assert _notes(client, admin_auth_headers, other_project) == []


def test_email_storage_failure_leaves_the_message_unseen(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    email_setup: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lab_tracker.capture_channels.dispatch as dispatch_module

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database is down")

    monkeypatch.setattr(dispatch_module, "stage_email", explode)
    imap = FakeImap({"5": _email(sender="alice@lab.example.org", to=email_setup.address)})

    report = _poll_email(client, imap)

    assert report["counts"]["failed"] == 1
    assert imap.flags["5"] == set()


def test_unverified_mail_is_rejected_before_its_body_is_read(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    email_setup: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lab_tracker.capture_channels.email_capture as email_module

    read_bodies: list[object] = []
    real_message_text = email_module._message_text

    def recording_message_text(message: Any) -> str:
        read_bodies.append(message)
        return real_message_text(message)

    monkeypatch.setattr(email_module, "_message_text", recording_message_text)
    pathological = "\n" * 2_000_000 + "On Mon, Bob wrote:\n" + "> q\n" * 1000
    imap = FakeImap(
        {
            "8": _email(
                sender="mallory@evil.example.org", to=email_setup.address, body=pathological
            ),
            "9": _email(
                sender="alice@lab.example.org <mallory@evil.example.org>",
                to=email_setup.address,
            ),
            "10": _email(sender="alice@lab.example.org", to=email_setup.address, body=pathological),
        }
    )

    started = time.perf_counter()
    report = _poll_email(client, imap)

    assert time.perf_counter() - started < 60
    assert report["counts"]["rejected_unknown_sender"] == 1
    assert report["counts"]["rejected_sender_missing_or_ambiguous"] == 1
    assert report["counts"]["stored"] == 1
    assert len(read_bodies) == 1  # only the verified message's body was read
    assert all("\\Seen" in imap.flags[uid] for uid in ("8", "9", "10"))
    [note] = _notes(client, admin_auth_headers, email_setup.project_id)
    assert note["created_by"] == email_setup.alice.user_id
    assert len(note["raw_content"]) <= 8000
