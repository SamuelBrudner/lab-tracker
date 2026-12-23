

from lab_tracker.rclone_remote_policy import RcloneRemotePolicy
from tests.support.api import (
    TEST_STORE_AUTHORITY_GRANT_ID,
)


def rclone_policy(*grants: str) -> RcloneRemotePolicy:
    return RcloneRemotePolicy.from_config(",".join(grants))


def create_store(client, headers, *, project_id, name, kind, root) -> None:
    response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": name,
            "kind": kind,
            "root": root,
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text


def create_remote_store(client, headers, *, project_id, **fields) -> dict:
    """Register one operator-approved remote store and return its record."""

    response = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
            **fields,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]
