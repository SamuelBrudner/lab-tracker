"""Schedule channel polls through the API, CLI and background ticker."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from lab_tracker.capture_channels.app_runtime import (
    start_capture_poller_tasks,
)
from lab_tracker.capture_channels.dispatch import run_due_pollers
from lab_tracker.models import utc_now
from tests.capture.channels.helpers import (
    NOW,
    _configure,
    _feed,
    _person,
    _project,
    _runtime,
    _vevent,
)


def test_pollers_are_isolated_rate_limited_and_skip_when_unconfigured(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = _project(client, admin_auth_headers, "Dispatch project")
    _configure(
        client,
        email_capture_address="capture@lab.example.org",
        email_capture_imap_host="imap.example.org",
        email_capture_imap_username="capture",
        email_capture_imap_password="pw",
        booking_calendars=json.dumps(
            [{"project_id": project_id, "url": "https://c.example.org/x.ics", "instrument": "X"}]
        ),
    )

    def broken_imap(host: str, port: int, timeout: float) -> Any:
        raise OSError("imap is down")

    clock = {"now": NOW}
    runtime = _runtime(
        client,
        imap_factory=broken_imap,
        calendar_fetcher=lambda url: _feed(
            _vevent("d1", "20260928T140000Z", "20260928T150000Z", "Ran anyway")
        ),
        clock=lambda: clock["now"],
    )

    first = {report.poller: report for report in run_due_pollers(runtime, trigger="t").pollers}
    assert first["email"].status == "failed"
    assert first["email"].errors == ["Could not connect to the capture mailbox."]
    assert first["bookings"].status == "ran"
    assert first["bookings"].counts["created"] == 1
    assert first["store_scans"].status == "not_configured"

    second = {report.poller: report for report in run_due_pollers(runtime, trigger="t").pollers}
    assert second["email"].status == "skipped_interval"
    assert second["bookings"].status == "skipped_interval"
    assert second["bookings"].next_eligible_at == NOW + timedelta(seconds=300)

    clock["now"] = NOW + timedelta(seconds=301)
    third = {report.poller: report for report in run_due_pollers(runtime, trigger="t").pollers}
    assert third["bookings"].status == "ran"
    assert third["bookings"].counts["unchanged"] == 1


def test_run_due_route_is_admin_only_and_accepts_the_scheduler_token(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    editor = _person(client, prefix="editor")
    token = client.post(
        "/auth/tokens",
        json={
            "label": "scheduler",
            "role": "admin",
            "read_only": True,
            "scope": "batch_run_due",
            "expires_at": (utc_now() + timedelta(days=1)).isoformat(),
        },
        headers=admin_auth_headers,
    ).json()["data"]["secret"]

    as_admin = client.post("/integrations/run-due", headers=admin_auth_headers)
    as_editor = client.post("/integrations/run-due", headers=editor.headers)
    as_scheduler = client.post(
        "/integrations/run-due", headers={"Authorization": f"Bearer {token}"}
    )

    assert as_admin.status_code == 200, as_admin.text
    assert {poller["status"] for poller in as_admin.json()["data"]["pollers"]} == {"not_configured"}
    assert as_editor.status_code == 403
    assert as_scheduler.status_code == 200, as_scheduler.text


def test_ticker_starts_only_when_enabled_and_configured(client: TestClient) -> None:
    async def started(**updates: Any) -> int:
        _configure(client, **updates)
        tasks = start_capture_poller_tasks(client.app)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    feeds = json.dumps(
        [{"project_id": str(uuid4()), "url": "https://c.example.org/x.ics", "instrument": "X"}]
    )
    assert asyncio.run(started(integrations_poller_enabled=False, booking_calendars=feeds)) == 0
    assert asyncio.run(started(integrations_poller_enabled=True, booking_calendars="")) == 0
    assert asyncio.run(started(integrations_poller_enabled=True, booking_calendars=feeds)) == 1


def test_integrations_poll_cli_reports_json(
    migrated_sqlite_database_url: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from lab_tracker.cli import main

    main(["integrations", "poll", "--only", "bookings"])

    report = json.loads(capsys.readouterr().out)
    assert report == {
        "trigger": "cli",
        "pollers": [
            {
                "poller": "bookings",
                "status": "not_configured",
                "started_at": None,
                "finished_at": None,
                "next_eligible_at": None,
                "counts": {},
                "errors": [],
            }
        ],
    }
