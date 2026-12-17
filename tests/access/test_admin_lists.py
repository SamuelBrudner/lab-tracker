"""An administrator can page through every account and group exactly once."""

from tests.support.accounts import register_test_user


def _check_pages(client, headers, path, key, expected):
    listing = client.get(path, headers=headers)
    assert listing.status_code == 200, listing.text
    ordered = [row[key] for row in listing.json()["data"]]
    assert set(ordered) == expected
    assert len(ordered) == len(expected)

    for offset in range(len(expected) + 1):
        response = client.get(path, headers=headers, params={"limit": 1, "offset": offset})
        assert response.status_code == 200, response.text
        page = response.json()
        assert page["meta"] == {"limit": 1, "offset": offset, "total": len(expected)}
        assert [row[key] for row in page["data"]] == ordered[offset : offset + 1]


def test_user_and_invitation_pages(client, admin_auth_headers):
    headers = admin_auth_headers
    admin = client.get("/auth/me", headers=headers).json()["data"]
    users = {
        admin["user_id"],
        register_test_user(client).user_id,
        register_test_user(client).user_id,
    }
    invites = set()
    for email in ("one@example.org", "two@example.org"):
        response = client.post("/auth/invitations", headers=headers, json={"email": email})
        assert response.status_code == 201, response.text
        invites.add(response.json()["data"]["invitation_id"])

    _check_pages(client, headers, "/auth/users", "user_id", users)
    _check_pages(client, headers, "/auth/invitations", "invitation_id", invites)


def test_group_and_member_pages(client, admin_auth_headers):
    headers = admin_auth_headers
    groups = []
    for name in ("West", "East"):
        response = client.post("/groups", headers=headers, json={"name": name})
        assert response.status_code == 201, response.text
        groups.append(response.json()["data"]["group_id"])

    path = f"/groups/{groups[0]}/members"
    members = {register_test_user(client).user_id, register_test_user(client).user_id}
    for user_id in members:
        added = client.post(path, headers=headers, json={"user_id": user_id, "role": "viewer"})
        assert added.status_code == 201, added.text

    _check_pages(client, headers, "/groups", "group_id", set(groups))
    _check_pages(client, headers, path, "user_id", members)
