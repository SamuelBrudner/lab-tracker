"""Capture Slack messages and slash commands for the mapped contributor."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from lab_tracker.capture_channels.slack import slack_signature
from tests.capture.channels.helpers import (
    _add_member,
    _configure,
    _notes,
    _person,
    _project,
)

SLACK_SECRET = "8f14e45fceea167a5a36dedd4bea2543"


def _slack_post(
    client: TestClient,
    path: str,
    body: bytes,
    *,
    timestamp: int | None = None,
    secret: str = SLACK_SECRET,
) -> Any:
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    return client.post(
        path,
        content=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": stamp,
            "X-Slack-Signature": slack_signature(secret, stamp, body),
        },
    )


@pytest.fixture()
def slack_setup(client: TestClient, admin_auth_headers: dict[str, str]) -> SimpleNamespace:
    alice = _person(client, prefix="alice")
    viewer = _person(client, prefix="viewer")
    project_id = _project(client, admin_auth_headers, "Slack project")
    _add_member(client, admin_auth_headers, project_id, alice, "contributor")
    _add_member(client, admin_auth_headers, project_id, viewer, "viewer")
    _configure(
        client,
        slack_signing_secret=SLACK_SECRET,
        slack_workspace_url="https://mylab.slack.com",
        slack_channel_projects=json.dumps({"C0LAB": project_id}),
        slack_users=json.dumps(
            {"U0ALICE": alice.username, "U0VIEW": viewer.user_id, "U0GHOST": "ghost-user"}
        ),
    )
    return SimpleNamespace(alice=alice, viewer=viewer, project_id=project_id)


def _command(
    user: str = "U0ALICE",
    channel: str = "C0LAB",
    text: str = "Rig 2 fly 12",
    trigger_id: str = "13345224609.738474920.8088930838d88f008e0",
) -> bytes:
    return urlencode(
        {
            "team_id": "T0TEAM",
            "channel_id": channel,
            "user_id": user,
            "text": text,
            "trigger_id": trigger_id,
            "command": "/lt",
        }
    ).encode()


def test_slack_capture_is_not_found_until_configured(client: TestClient) -> None:
    response = _slack_post(client, "/integrations/slack/commands", _command())
    assert response.status_code == 404


def test_slash_command_stages_a_note_authored_by_the_mapped_user(
    client: TestClient, admin_auth_headers: dict[str, str], slack_setup: SimpleNamespace
) -> None:
    response = _slack_post(client, "/integrations/slack/commands", _command())

    assert response.status_code == 200, response.text
    assert response.json()["response_type"] == "ephemeral"
    assert "Saved to Lab Tracker" in response.json()["text"]
    [note] = _notes(client, admin_auth_headers, slack_setup.project_id)
    assert note["raw_content"] == "Rig 2 fly 12"
    assert note["status"] == "staged"
    assert note["created_by"] == slack_setup.alice.user_id
    assert note["origin_provider"] == "slack"
    metadata = note["metadata"]
    assert metadata["capture_channel"] == "slack"
    assert metadata["slack_channel_id"] == "C0LAB"
    assert metadata["slack_user_id"] == "U0ALICE"
    assert note["client_capture_id"].startswith("slack-cmd:")

    replay = _slack_post(client, "/integrations/slack/commands", _command())
    assert "already saved" in replay.json()["text"]
    assert len(_notes(client, admin_auth_headers, slack_setup.project_id)) == 1

    # A second invocation with identical text is a new observation.
    another = _slack_post(client, "/integrations/slack/commands", _command(trigger_id="4.5.6"))
    assert another.status_code == 200, another.text
    saved = _notes(client, admin_auth_headers, slack_setup.project_id)
    assert len({n["note_id"] for n in saved}) == 2
    assert [n["raw_content"] for n in saved] == ["Rig 2 fly 12"] * 2


def test_message_shortcut_records_permalink_and_is_idempotent_per_saver(
    client: TestClient, admin_auth_headers: dict[str, str], slack_setup: SimpleNamespace
) -> None:
    casey = _person(client, prefix="casey")
    _add_member(client, admin_auth_headers, slack_setup.project_id, casey, "contributor")
    savers = {"U0ALICE": slack_setup.alice.user_id, "U0CASEY": casey.user_id}
    _configure(client, slack_users=json.dumps(savers))
    payload = {
        "type": "message_action",
        "team": {"id": "T0TEAM"},
        "channel": {"id": "C0LAB"},
        "message": {
            "ts": "1727712345.000200",
            "user": "U0BOB",
            "text": "Flow run &amp; plate map attached " + "x" * 9000,
        },
    }
    for user in savers:
        for click in (1, 2):
            action = {**payload, "user": {"id": user}, "trigger_id": f"{user}.1.{click}"}
            body = urlencode({"payload": json.dumps(action)}).encode()
            response = _slack_post(client, "/integrations/slack/interactivity", body)
            assert response.status_code == 200, response.text

    notes = _notes(client, admin_auth_headers, slack_setup.project_id)
    assert len(notes) == len(savers)
    assert {n["metadata"]["slack_user_id"]: n["created_by"] for n in notes} == savers
    note = notes[0]
    metadata = note["metadata"]
    assert metadata["slack_permalink"] == "https://mylab.slack.com/archives/C0LAB/p1727712345000200"
    assert metadata["slack_message_ts"] == "1727712345.000200"
    assert metadata["slack_message_user_id"] == "U0BOB"
    assert metadata["captured_at"].startswith("2024-09-30T")
    assert metadata["capture_text_truncated"] == "True"
    assert note["raw_content"].startswith("Flow run & plate map")
    assert len(note["raw_content"]) <= 8000
    assert all(n["raw_content"] == note["raw_content"] for n in notes)


@pytest.mark.parametrize(
    ("user", "channel", "expected"),
    [
        ("U0ALICE", "C0OTHER", "not connected to a Lab Tracker project"),
        ("U0STRANGER", "C0LAB", "not linked to a Lab Tracker user"),
        ("U0GHOST", "C0LAB", "not linked to a Lab Tracker user"),
        ("U0VIEW", "C0LAB", "not a contributor"),
    ],
)
def test_unmapped_or_unauthorized_slack_captures_store_nothing(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    slack_setup: SimpleNamespace,
    user: str,
    channel: str,
    expected: str,
) -> None:
    response = _slack_post(client, "/integrations/slack/commands", _command(user, channel))

    assert response.status_code == 200
    assert expected in response.json()["text"]
    assert _notes(client, admin_auth_headers, slack_setup.project_id) == []


def test_stale_or_tampered_slack_requests_are_rejected(
    client: TestClient, admin_auth_headers: dict[str, str], slack_setup: SimpleNamespace
) -> None:
    stale = _slack_post(
        client, "/integrations/slack/commands", _command(), timestamp=int(time.time()) - 3600
    )
    forged = _slack_post(
        client, "/integrations/slack/commands", _command(), secret="wrong-secret-0123456789"
    )
    body = _command()
    stamp = str(int(time.time()))
    tampered = client.post(
        "/integrations/slack/commands",
        content=body.replace(b"Rig", b"Rug"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": stamp,
            "X-Slack-Signature": slack_signature(SLACK_SECRET, stamp, body),
        },
    )

    assert [stale.status_code, forged.status_code, tampered.status_code] == [401, 401, 401]
    assert _notes(client, admin_auth_headers, slack_setup.project_id) == []


def test_oversized_slack_timestamp_is_a_401_not_a_500(
    client: TestClient, slack_setup: SimpleNamespace
) -> None:
    body = _command()
    response = client.post(
        "/integrations/slack/commands",
        content=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": "9" * 5000,
            "X-Slack-Signature": "v0=" + "0" * 64,
        },
    )
    assert response.status_code == 401
