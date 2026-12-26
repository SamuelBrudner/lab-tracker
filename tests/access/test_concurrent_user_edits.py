"""Concurrent account updates must leave an administrator who can sign in."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from lab_tracker.auth import Role
from tests.support.accounts import register_test_user


@pytest.mark.parametrize(
    "backend",
    ["client", pytest.param("postgres_client", marks=pytest.mark.postgres)],
    ids=["sqlite", "postgres"],
)
def test_simultaneous_role_and_password_edits_keep_one_admin(request, backend):
    client = request.getfixturevalue(backend)
    admins = [register_test_user(client, role=Role.ADMIN) for _ in range(2)]
    start = Barrier(2, timeout=10)

    def edit(account):
        start.wait()
        return client.patch(
            f"/auth/users/{account.user_id}",
            headers=account.headers,
            json={"role": "viewer", "password": "replacement-secret"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, admins))

    assert sorted(response.status_code for response in results) == [200, 422]
    for account, result in zip(admins, results, strict=True):
        password = "replacement-secret" if result.status_code == 200 else "secret"
        login = client.post(
            "/auth/login", json={"username": account.username, "password": password}
        )
        assert login.status_code == 200, login.text
        expected_role = "viewer" if result.status_code == 200 else "admin"
        assert login.json()["data"]["user"]["role"] == expected_role
        if result.status_code == 422:
            assert "At least one admin" in result.json()["error"]["message"]
            token = login.json()["data"]["access_token"]
            users = client.get("/auth/users", headers={"Authorization": f"Bearer {token}"})
            assert users.status_code == 200, users.text
            assert sorted(user["role"] for user in users.json()["data"]) == ["admin", "viewer"]
