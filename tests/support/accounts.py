"""Create actors for direct API calls and accounts for HTTP requests."""

from dataclasses import dataclass
from uuid import uuid4

from fastapi.testclient import TestClient

from lab_tracker.auth import AuthContext, Role


@dataclass(frozen=True)
class TestUser:
    headers: dict[str, str]
    user_id: str
    username: str


def register_test_user(
    client: TestClient,
    *,
    role: Role = Role.VIEWER,
    username_prefix: str = "user",
) -> TestUser:
    username = f"{username_prefix}-{uuid4().hex[:8]}"
    password = "secret"
    user = client.app.state.auth_service.register_user(
        username=username,
        password=password,
        role=role,
    )
    login_response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )
    assert login_response.status_code == 200
    token = login_response.json()["data"]["access_token"]
    return TestUser(
        headers={"Authorization": f"Bearer {token}"},
        user_id=str(user.user_id),
        username=username,
    )


def make_actor(role: Role = Role.ADMIN) -> AuthContext:
    return AuthContext(user_id=uuid4(), role=role)
