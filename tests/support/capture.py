"""Run SDK calls against the test app and read the saved note bytes independently."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from lab_tracker_client import LabTracker


def in_process_tracker(
    client: TestClient,
    headers: dict[str, str],
    project_id: str | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> LabTracker:
    """Create a fresh SDK client, optionally wrapping the app transport to simulate failures."""

    return LabTracker(
        base_url="http://testserver",
        access_token=headers["Authorization"].split()[1],
        transport=client._transport if transport is None else transport,
        default_project_id=project_id,
    )


def cli_tracker(
    client: TestClient, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> LabTracker:
    """Point every CLI command at the app and return a separate client for verification."""

    def connect():
        return in_process_tracker(client, headers)

    monkeypatch.setattr(LabTracker, "from_env", connect)
    return connect()


def download_note(client: TestClient, headers: dict[str, str], note: Mapping[str, Any]) -> bytes:
    response = client.get(f"/notes/{note['note_id']}/raw", headers=headers)
    response.raise_for_status()
    return response.content
