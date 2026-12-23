"""Start a channel poll and inspect the records saved by the test app."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from typing import Any

from fastapi.testclient import TestClient

from lab_tracker.auth import Role
from lab_tracker.capture_channels.app_runtime import (
    capture_runtime_from_app,
)
from lab_tracker.capture_channels.dispatch import CaptureRuntime
from tests.support.accounts import TestUser, register_test_user

NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)


def _person(client: TestClient, *, role: Role = Role.EDITOR, prefix: str = "user") -> TestUser:
    return register_test_user(client, role=role, username_prefix=prefix)


def _project(client: TestClient, headers: dict[str, str], name: str = "Capture project") -> str:
    response = client.post("/projects", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return str(response.json()["data"]["project_id"])


def _add_member(
    client: TestClient, admin: dict[str, str], project_id: str, person: TestUser, role: str
) -> None:
    response = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": person.user_id, "role": role},
        headers=admin,
    )
    assert response.status_code == 201, response.text


def _configure(client: TestClient, **updates: Any) -> None:
    app = client.app
    app.state.settings = app.state.settings.model_copy(update=updates)
    app.state.capture_runtime = None


def _notes(client: TestClient, admin: dict[str, str], project_id: str) -> list[dict[str, Any]]:
    response = client.get("/notes", params={"project_id": project_id, "limit": 200}, headers=admin)
    assert response.status_code == 200, response.text
    return list(response.json()["data"])


def _runtime(client: TestClient, **overrides: Any) -> CaptureRuntime:
    client.app.state.capture_runtime = None
    runtime = dataclasses.replace(capture_runtime_from_app(client.app), **overrides)
    client.app.state.capture_runtime = runtime
    return runtime


def _feed(*events: str) -> bytes:
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join(events) + "END:VCALENDAR\r\n").encode()


def _vevent(uid: str, start: str, end: str, summary: str, extra: str = "") -> str:
    return (
        f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTART:{start}\r\nDTEND:{end}\r\n"
        f"SUMMARY:{summary}\r\nORGANIZER;CN=Alice:mailto:alice@lab.example.org\r\n{extra}"
        "END:VEVENT\r\n"
    )
