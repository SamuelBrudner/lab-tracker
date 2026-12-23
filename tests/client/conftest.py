"""Exercise client commands against the same local API used to verify their results."""

import pytest

from tests.support.capture import cli_tracker


@pytest.fixture
def api(client, admin_auth_headers):
    def request(method, path, **fields):
        response = client.request(
            method, path, headers=admin_auth_headers, json=fields if fields else None
        )
        response.raise_for_status()
        return response.json()["data"]

    return request


@pytest.fixture
def tracker(client, admin_auth_headers, monkeypatch):
    with cli_tracker(client, admin_auth_headers, monkeypatch) as sdk:
        yield sdk
