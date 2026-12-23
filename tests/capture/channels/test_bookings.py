"""Save bookings and update their suggestions on the next calendar poll."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from lab_tracker.auth import LOCAL_AUTH_USER_ID
from lab_tracker.capture_channels.dispatch import run_due_pollers
from tests.capture.channels.helpers import (
    NOW,
    _configure,
    _feed,
    _notes,
    _project,
    _runtime,
    _vevent,
)


def test_booking_feed_upserts_system_authored_staged_notes(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Bookings project")
    _configure(
        client,
        booking_calendars=json.dumps(
            [
                {
                    "project_id": project_id,
                    "url": "https://calendar.example.org/confocal.ics?token=secret",
                    "instrument": "Confocal 1",
                }
            ]
        ),
    )
    feed = {
        "body": _feed(
            _vevent("b1", "20260928T140000Z", "20260928T160000Z", "Alice - live imaging"),
            _vevent("far", "20261101T140000Z", "20261101T150000Z", "Too far out"),
            _vevent(
                "gone", "20260929T140000Z", "20260929T150000Z", "Cancelled", "STATUS:CANCELLED\r\n"
            ),
        )
    }
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        return feed["body"]

    runtime = _runtime(client, calendar_fetcher=fetch, clock=lambda: NOW)
    first = run_due_pollers(runtime, trigger="test", only=["bookings"]).pollers[0]

    assert first.status == "ran"
    assert first.counts["created"] == 1
    assert first.counts["cancelled_not_captured"] == 1
    [note] = _notes(client, admin_auth_headers, project_id)
    assert note["created_by"] == str(LOCAL_AUTH_USER_ID)  # the SYSTEM principal, never a person
    assert note["created_by_user_id"] is None
    metadata = note["metadata"]
    assert metadata["capture_channel"] == "ics"
    assert metadata["evidence_capture_kind"] == "instrument_booking"
    assert metadata["booking_uid"] == "b1"
    assert metadata["booking_start"] == "2026-09-28T14:00:00+00:00"
    assert metadata["booking_end"] == "2026-09-28T16:00:00+00:00"
    assert metadata["booking_instrument"] == "Confocal 1"
    assert metadata["booking_summary"] == "Alice - live imaging"
    assert metadata["booking_organizer"] == "alice@lab.example.org"
    assert "secret" not in json.dumps(note)

    # The booking moves an hour later and is then cancelled: the staged note follows.
    feed["body"] = _feed(
        _vevent("b1", "20260928T140000Z", "20260928T170000Z", "Alice - live imaging (long)")
    )
    second = run_due_pollers(runtime, trigger="test", only=["bookings"], force=True).pollers[0]
    assert second.counts["updated"] == 1
    feed["body"] = _feed(
        _vevent("b1", "20260928T140000Z", "20260928T170000Z", "x", "STATUS:CANCELLED\r\n")
    )
    run_due_pollers(runtime, trigger="test", only=["bookings"], force=True)
    [note] = _notes(client, admin_auth_headers, project_id)
    assert note["metadata"]["booking_end"] == "2026-09-28T17:00:00+00:00"
    assert note["metadata"]["booking_status"] == "cancelled"
    assert "booking_updated_at" in note["metadata"]

    # Once a person reviews the capture, the feed never rewrites it.
    archived = client.post(
        f"/notes/{note['note_id']}/archive",
        json={"reason": "reviewed_not_relevant"},
        headers=admin_auth_headers,
    )
    assert archived.status_code == 200, archived.text
    feed["body"] = _feed(_vevent("b1", "20260928T140000Z", "20260928T180000Z", "changed"))
    last = run_due_pollers(runtime, trigger="test", only=["bookings"], force=True).pollers[0]
    assert last.counts["left_reviewed"] == 1


@pytest.fixture
def booking_calendar(client, admin_auth_headers):
    project = _project(client, admin_auth_headers)
    calendar = {
        "project_id": project,
        "url": "https://calendar.example.org/room.ics",
        "instrument": "Room",
    }
    _configure(client, booking_calendars=json.dumps([calendar]))
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    def poll(*events):
        runtime = _runtime(client, calendar_fetcher=lambda _: _feed(*events), clock=lambda: now)
        result = run_due_pollers(runtime, trigger="test", only=["bookings"], force=True).pollers[0]
        assert result.status == "ran"
        response = client.get(
            f"/projects/{project}/session-suggestions", headers=admin_auth_headers
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]["suggestions"]

    return project, now, poll


def test_cancelled_booking_releases_the_days_captures(client, admin_auth_headers, booking_calendar):
    project, now, poll = booking_calendar
    start = now - timedelta(hours=7)
    captures = []
    for minute in (10, 20, 30):
        response = client.post(
            "/notes",
            headers=admin_auth_headers,
            json={
                "project_id": project,
                "raw_content": f"reading {minute}",
                "status": "staged",
                "metadata": {"captured_at": start.replace(minute=minute).isoformat()},
            },
        )
        assert response.status_code == 201, response.text
        captures.append(response.json()["data"]["note_id"])
    slot = (
        "one",
        start.strftime("%Y%m%dT%H%M%SZ"),
        (start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ"),
        "Slot",
    )
    (day,) = poll()
    assert day["kind"] == "start_session_from_captures"
    assert day["capture_note_ids"] == captures
    (active,) = poll(_vevent(*slot))
    assert active["kind"] == "start_session_from_booking"
    booking = active["booking_note_id"]
    assert active["capture_note_ids"] == [booking, *captures]

    (restored,) = poll(_vevent(*slot, "STATUS:CANCELLED\r\n"))
    saved = client.get(f"/notes/{booking}", headers=admin_auth_headers).json()["data"]
    assert saved["metadata"]["booking_status"] == "cancelled"
    assert restored["suggestion_id"] == day["suggestion_id"]
    assert restored["capture_note_ids"] == captures


def test_a_rescheduled_booking_keeps_one_note_and_one_suggestion(booking_calendar):
    _, now, poll = booking_calendar

    def event(hours_ago):
        start = now - timedelta(hours=hours_ago)
        return _vevent(
            "one-off",
            start.strftime("%Y%m%dT%H%M%SZ"),
            (start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ"),
            "Instrument",
        )

    (original,) = poll(event(7))
    for hours in (5, 5, 3):
        (updated,) = poll(event(hours))
        assert updated["booking_note_id"] == original["booking_note_id"]
        assert updated["suggestion_id"] == original["suggestion_id"]
        assert datetime.fromisoformat(updated["start_at"].replace("Z", "+00:00")) == (
            now - timedelta(hours=hours)
        )


def test_a_move_outside_the_window_clears_only_the_old_suggestion(
    client, admin_auth_headers, booking_calendar
):
    project, now, poll = booking_calendar

    def booking(uid, start):
        return _vevent(
            uid,
            start.strftime("%Y%m%dT%H%M%SZ"),
            (start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ"),
            "Instrument",
        )

    [original] = poll(booking("one", now - timedelta(hours=4)))
    later = now + timedelta(days=8)
    for _ in range(2):
        assert poll(booking("one", later), booking("other", later)) == []
    [saved] = _notes(client, admin_auth_headers, project)
    assert saved["note_id"] == original["booking_note_id"]
    assert datetime.fromisoformat(saved["metadata"]["booking_start"]) == later
    [returned] = poll(booking("one", now - timedelta(hours=2)))
    assert returned["booking_note_id"] == original["booking_note_id"]
    assert returned["suggestion_id"] == original["suggestion_id"]


@pytest.mark.parametrize("date", ["2026-03-08", "2026-11-01", "2026-05-10"])
def test_all_day_bookings_end_at_the_next_local_midnight(client, admin_auth_headers, date):
    project = _project(client, admin_auth_headers)
    zone = ZoneInfo("America/New_York")
    start = datetime.fromisoformat(date).replace(tzinfo=zone)
    end = start + timedelta(days=1)
    calendar = {
        "project_id": project,
        "url": "https://calendar.example.org/room.ics",
        "instrument": "Room",
        "timezone": zone.key,
    }
    _configure(client, booking_calendars=json.dumps([calendar]))
    events = _feed(
        *(
            f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTART;VALUE=DATE:{start:%Y%m%d}\r\n"
            f"{extra}SUMMARY:All day\r\nEND:VEVENT\r\n"
            for uid, extra in (
                ("implicit", ""),
                ("duration", "DURATION:P1D\r\n"),
                ("explicit", f"DTEND;VALUE=DATE:{end:%Y%m%d}\r\n"),
            )
        )
    )
    runtime = _runtime(
        client, calendar_fetcher=lambda _: events, clock=lambda: start.astimezone(timezone.utc)
    )
    for _ in range(2):
        poll = run_due_pollers(runtime, trigger="test", only=["bookings"], force=True)
        assert poll.pollers[0].status == "ran"
    notes = _notes(client, admin_auth_headers, project)
    assert len(notes) == 3
    for note in notes:
        metadata = note["metadata"]
        assert datetime.fromisoformat(metadata["booking_start"]) == start
        assert datetime.fromisoformat(metadata["booking_end"]) == end


def test_first_booking_override_keeps_one_note_and_releases_a_cancelled_slot(
    client, admin_auth_headers, booking_calendar
):
    project, now, poll = booking_calendar

    def stamp(hours):
        return (now - timedelta(hours=hours)).strftime("%Y%m%dT%H%M%SZ")

    def occurrence(title, start, original, extra=""):
        return _vevent(
            "series",
            stamp(start),
            stamp(start - 1),
            title,
            f"RECURRENCE-ID:{stamp(original)}\r\n{extra}",
        )

    master = _vevent(
        "series", stamp(9), stamp(8), "First", "RRULE:FREQ=HOURLY;INTERVAL=3;COUNT=2\r\n"
    )
    second = occurrence("Second", 6, 6)
    original = {s["booking_summary"]: s for s in poll(master, second)}
    assert set(original) == {"First", "Second"}
    for _ in range(2):
        changed = poll(master, second, occurrence("First", 3, 9))
        assert len(changed) == 2
        for slot in changed:
            before = original[slot["booking_summary"]]
            assert slot["suggestion_id"] == before["suggestion_id"]
            assert slot["booking_note_id"] == before["booking_note_id"]
        assert len(_notes(client, admin_auth_headers, project)) == 2
        moved = next(slot for slot in changed if slot["booking_summary"] == "First")
        assert datetime.fromisoformat(moved["start_at"].replace("Z", "+00:00")) == now - timedelta(
            hours=3
        )
    [remaining] = poll(master, second, occurrence("First", 9, 9, "STATUS:CANCELLED\r\n"))
    assert remaining["booking_note_id"] == original["Second"]["booking_note_id"]
    assert len(_notes(client, admin_auth_headers, project)) == 2


def test_each_calendar_occurrence_keeps_its_suggestion_when_resynced_or_moved(booking_calendar):
    _, now, poll = booking_calendar

    def stamp(hours):
        return (now - timedelta(hours=hours)).strftime("%Y%m%dT%H%M%SZ")

    first = _vevent("series", stamp(9), stamp(8), "First")
    other = _vevent("other", stamp(9), stamp(8), "Unrelated")
    recurrence = f"RECURRENCE-ID:{stamp(6)}\r\n"
    second = _vevent("series", stamp(6), stamp(5), "Second", recurrence)
    moved = _vevent("series", stamp(3), stamp(2), "Second", recurrence)

    def identities(suggestions):
        assert len(suggestions) == len({s["suggestion_id"] for s in suggestions}) == 3
        return {
            s["booking_summary"]: (s["booking_note_id"], s["suggestion_id"]) for s in suggestions
        }

    expected = identities(poll(first, second, other))
    assert set(expected) == {"First", "Second", "Unrelated"}
    assert identities(poll(first, second, other)) == expected
    updated = poll(first, moved, other)
    assert identities(updated) == expected
    changed = next(s for s in updated if s["booking_summary"] == "Second")
    assert datetime.fromisoformat(changed["start_at"].replace("Z", "+00:00")) == now - timedelta(
        hours=3
    )


def test_one_failing_feed_does_not_stop_the_next(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Two feeds")
    _configure(
        client,
        booking_calendars=json.dumps(
            [
                {
                    "project_id": project_id,
                    "url": "https://down.example.org/a.ics",
                    "instrument": "A",
                },
                {
                    "project_id": project_id,
                    "url": "https://up.example.org/b.ics",
                    "instrument": "B",
                },
            ]
        ),
    )

    def fetch(url: str) -> bytes:
        if "down" in url:
            raise OSError("connection refused")
        return _feed(_vevent("ok", "20260928T140000Z", "20260928T150000Z", "Works"))

    runtime = _runtime(client, calendar_fetcher=fetch, clock=lambda: NOW)
    [report] = run_due_pollers(runtime, trigger="test", only=["bookings"]).pollers

    assert report.status == "ran"
    assert report.counts["feeds_failed"] == 1
    assert report.counts["created"] == 1
    assert report.errors and "down.example.org" not in report.errors[0]


def test_a_poller_out_of_budget_leaves_work_for_its_next_run(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Budget project")
    _configure(
        client,
        booking_calendars=json.dumps(
            [
                {"project_id": project_id, "url": "https://a.example.org/a.ics", "instrument": "A"},
                {"project_id": project_id, "url": "https://b.example.org/b.ics", "instrument": "B"},
            ]
        ),
    )
    fetched: list[str] = []

    def fetch(url: str) -> bytes:
        fetched.append(url)
        return _feed()

    runtime = _runtime(client, calendar_fetcher=fetch, clock=lambda: NOW, poller_budget_seconds=0.0)
    [report] = run_due_pollers(runtime, trigger="test", only=["bookings"]).pollers

    assert report.status == "ran"
    assert report.counts == {"feeds_left_for_next_poll": 2}
    assert fetched == []
