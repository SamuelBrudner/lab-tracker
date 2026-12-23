from __future__ import annotations

import asyncio
import json
from threading import Event

import httpx
import pytest

from lab_tracker import mcp_server
from tests.support.mcp import (
    PROJECT_ID,
    _json_response,
)


def test_client_service_login_sends_bearer_auth_to_protected_routes() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/auth/login":
            return _json_response(200, {"data": {"access_token": "token-1"}})
        if request.url.path == "/projects":
            return _json_response(200, {"data": [], "meta": {"total": 0}})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="mcp-user",
            password="mcp-pass",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.list_projects()
    finally:
        client.close()

    assert payload["data"] == []
    assert seen == [
        ("POST", "/auth/login", None),
        ("GET", "/projects", "Bearer token-1"),
    ]


def test_client_static_api_key_skips_login_and_sends_bearer() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/auth/login":
            return _json_response(500, {"error": {"message": "login should not run"}})
        if request.url.path == "/projects":
            return _json_response(200, {"data": [], "meta": {"total": 0}})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="mcp-user",
            password="mcp-pass",
            api_key="lpat_secret",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.list_projects()
    finally:
        client.close()

    assert payload["data"] == []
    assert seen == [("GET", "/projects", "Bearer lpat_secret")]


def test_client_static_api_key_does_not_retry_revoked_token() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        return _json_response(401, {"error": {"message": "revoked lpat_secret"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver", api_key="lpat_secret"),
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIAuthError, match="revoked"):
            client.list_projects()
    finally:
        client.close()

    assert seen == [("GET", "/projects", "Bearer lpat_secret")]


def test_static_api_key_401_error_is_self_describing_and_actionable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(401, {"error": {"message": "Invalid credentials"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://lab.example.test", api_key="lpat_secret"),
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIAuthError) as excinfo:
            client.list_projects()
    finally:
        client.close()

    message = str(excinfo.value)
    # Names the rejected credential (not a generic 401), the two likely causes,
    # and the remediation — and never leaks the secret (GH #74).
    assert "LAB_TRACKER_MCP_API_KEY" in message
    assert "lpat_secret" not in message
    assert "relaunch" in message.lower()
    assert "lt auth repair" in message
    assert excinfo.value.status_code == 401


def test_username_password_login_401_steers_to_lpat_and_names_user() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/login":
            return _json_response(401, {"error": {"message": "Invalid credentials"}})
        return _json_response(200, {"data": [], "meta": {"total": 0}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://lab.example.test",
            username="home-test-admin",
            password="stale-pass",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIAuthError) as excinfo:
            client.list_projects()
    finally:
        client.close()

    message = str(excinfo.value)
    assert "home-test-admin" in message  # names the failing user (GH #79)
    assert "deprecated" in message.lower()
    assert "lt auth repair" in message
    assert "protected profile" in message
    assert "stale-pass" not in message


def test_no_credentials_error_recommends_lpat_first() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(401, {"error": {"message": "Invalid credentials"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://lab.example.test"),
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIAuthError) as excinfo:
            client.list_projects()
    finally:
        client.close()

    message = str(excinfo.value)
    assert "lt auth repair" in message
    assert "protected profile" in message
    assert "deprecated" in message.lower()


def test_username_password_login_emits_deprecation_warning(capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/login":
            return _json_response(200, {"data": {"access_token": "token-1"}})
        return _json_response(200, {"data": [], "meta": {"total": 0}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://lab.example.test", username="svc", password="pw"),
        transport=httpx.MockTransport(handler),
    )
    try:
        client.list_projects()  # succeeds, but the deprecated path still warns
    finally:
        client.close()

    err = capsys.readouterr().err
    assert "deprecated" in err.lower()
    assert "LAB_TRACKER_MCP_API_KEY" in err
    assert "lt auth doctor" in err


def test_ensure_mcp_target_safe_warns_and_boots_on_startup_auth_failure(
    monkeypatch, capsys
) -> None:
    class FailingClient:
        def __init__(self, _settings):
            pass

        def readiness(self):
            raise mcp_server.LabTrackerAPIAuthError(
                "Invalid credentials", status_code=401, code="auth_error"
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr(mcp_server, "LabTrackerAPIClient", FailingClient)

    # Fail-soft: must NOT raise (server still boots), but must warn loudly to stderr.
    mcp_server._ensure_mcp_target_safe(
        mcp_server.MCPSettings(base_url="http://lab.example.test", api_key="lpat_secret")
    )

    err = capsys.readouterr().err
    assert "startup auth probe failed" in err
    assert "http://lab.example.test" in err
    assert "LAB_TRACKER_MCP_API_KEY" in err
    assert "lpat_secret" not in err


def test_ensure_mcp_target_safe_reports_startup_403_as_credential_problem(
    monkeypatch, capsys
) -> None:
    # A 403 on the probe is a credential-capability problem, not an unreachable
    # target, so it gets the credential diagnostic rather than "API unavailable".
    class ForbiddenClient:
        def __init__(self, _settings):
            pass

        def readiness(self):
            raise mcp_server.LabTrackerAPIPermissionError(
                "Not permitted for this token.", status_code=403, code="service_forbidden"
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr(mcp_server, "LabTrackerAPIClient", ForbiddenClient)

    mcp_server._ensure_mcp_target_safe(
        mcp_server.MCPSettings(base_url="http://lab.example.test", api_key="lpat_secret")
    )

    err = capsys.readouterr().err
    assert "startup auth probe failed (HTTP 403)" in err
    assert "unavailable" not in err
    assert "lpat_secret" not in err


def test_mcp_settings_from_env_accepts_api_key_aliases(monkeypatch) -> None:
    monkeypatch.setenv("LAB_TRACKER_MCP_API_KEY", "lpat_primary")
    monkeypatch.setenv("LAB_TRACKER_MCP_TOKEN", "lpat_alias")
    assert mcp_server.MCPSettings.from_env().api_key == "lpat_primary"

    monkeypatch.delenv("LAB_TRACKER_MCP_API_KEY")
    assert mcp_server.MCPSettings.from_env().api_key == "lpat_alias"


def test_mcp_settings_from_env_falls_back_to_connection_profile(monkeypatch, tmp_path) -> None:
    config_dir = tmp_path / "lab-tracker"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "base_url": "https://profile.lab.example.test/",
                "access_token": "lpat_profile",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(config_dir))
    for name in (
        "LAB_TRACKER_BASE_URL",
        "LAB_TRACKER_MCP_BASE_URL",
        "LAB_TRACKER_MCP_USERNAME",
        "LAB_TRACKER_MCP_PASSWORD",
        "LAB_TRACKER_MCP_API_KEY",
        "LAB_TRACKER_MCP_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = mcp_server.MCPSettings.from_env()

    assert settings.base_url == "https://profile.lab.example.test"
    assert settings.api_key == "lpat_profile"
    assert settings.username is None
    assert settings.password is None


def test_mcp_settings_from_env_values_override_connection_profile(monkeypatch, tmp_path) -> None:
    config_dir = tmp_path / "lab-tracker"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "base_url": "https://profile.lab.example.test",
                "access_token": "lpat_profile",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LAB_TRACKER_MCP_BASE_URL", "https://env.lab.example.test/")
    monkeypatch.setenv("LAB_TRACKER_MCP_API_KEY", "lpat_env")
    monkeypatch.setenv("LAB_TRACKER_MCP_USERNAME", "env-user")
    monkeypatch.setenv("LAB_TRACKER_MCP_PASSWORD", "env-password")

    settings = mcp_server.MCPSettings.from_env()

    assert settings.base_url == "https://env.lab.example.test"
    assert settings.api_key == "lpat_env"
    assert settings.username == "env-user"
    assert settings.password == "env-password"


def test_mcp_settings_from_env_suppresses_profile_token_for_username(monkeypatch, tmp_path) -> None:
    config_dir = tmp_path / "lab-tracker"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "base_url": "https://profile.lab.example.test",
                "access_token": "lpat_profile",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LAB_TRACKER_MCP_USERNAME", "legacy-user")
    monkeypatch.delenv("LAB_TRACKER_MCP_API_KEY", raising=False)
    monkeypatch.delenv("LAB_TRACKER_MCP_TOKEN", raising=False)

    settings = mcp_server.MCPSettings.from_env()

    assert settings.base_url == "https://profile.lab.example.test"
    assert settings.username == "legacy-user"
    assert settings.api_key is None


def test_mcp_settings_from_env_suppresses_profile_token_for_different_server(
    monkeypatch, tmp_path
) -> None:
    config_dir = tmp_path / "lab-tracker"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "base_url": "https://profile.lab.example.test",
                "access_token": "lpat_profile",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("LAB_TRACKER_MCP_BASE_URL", "https://other.lab.example.test/")
    monkeypatch.delenv("LAB_TRACKER_MCP_USERNAME", raising=False)
    monkeypatch.delenv("LAB_TRACKER_MCP_API_KEY", raising=False)
    monkeypatch.delenv("LAB_TRACKER_MCP_TOKEN", raising=False)

    settings = mcp_server.MCPSettings.from_env()

    assert settings.base_url == "https://other.lab.example.test"
    assert settings.api_key is None


@pytest.mark.parametrize("profile_text", [None, "{not valid json"])
def test_mcp_settings_from_env_ignores_missing_or_malformed_profile(
    monkeypatch, tmp_path, profile_text
) -> None:
    config_dir = tmp_path / "lab-tracker"
    config_dir.mkdir()
    if profile_text is not None:
        (config_dir / "config.json").write_text(profile_text, encoding="utf-8")
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(config_dir))
    for name in (
        "LAB_TRACKER_BASE_URL",
        "LAB_TRACKER_MCP_BASE_URL",
        "LAB_TRACKER_MCP_USERNAME",
        "LAB_TRACKER_MCP_PASSWORD",
        "LAB_TRACKER_MCP_API_KEY",
        "LAB_TRACKER_MCP_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = mcp_server.MCPSettings.from_env()

    assert settings.base_url == mcp_server.DEFAULT_BASE_URL
    assert settings.api_key is None


def test_mcp_api_error_redacts_bearer_and_lpat_secrets() -> None:
    exc = mcp_server.LabTrackerAPIUnavailableError(
        "GET failed with Authorization: Bearer lpat_supersecret",
        issues=[{"message": "token lpat_supersecret failed"}],
    )

    payload = mcp_server.lab_tracker_api_error("lab_tracker_readiness", exc)

    message = payload["error"]["message"]
    issues = payload["error"]["issues"]
    assert "lpat_supersecret" not in message
    assert "Bearer [REDACTED]" in message
    assert "lpat_supersecret" not in json.dumps(issues)


def test_client_retries_once_after_expired_token() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/auth/login":
            token = f"token-{sum(1 for _, path, _ in calls if path == '/auth/login')}"
            return _json_response(200, {"data": {"access_token": token}})
        if request.url.path == "/projects":
            if request.headers.get("authorization") == "Bearer token-1":
                return _json_response(401, {"error": {"message": "expired"}})
            return _json_response(200, {"data": [{"project_id": "p1"}]})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="mcp-user",
            password="mcp-pass",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.list_projects()
    finally:
        client.close()

    assert payload["data"] == [{"project_id": "p1"}]
    assert calls == [
        ("POST", "/auth/login", None),
        ("GET", "/projects", "Bearer token-1"),
        ("POST", "/auth/login", None),
        ("GET", "/projects", "Bearer token-2"),
    ]


def test_client_does_not_remint_or_retry_after_opaque_not_found() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/auth/login":
            return _json_response(200, {"data": {"access_token": "token-1"}})
        if request.url.path == f"/projects/{PROJECT_ID}/publication-readiness":
            return _json_response(
                404,
                {
                    "error": {
                        "code": "not_found",
                        "message": "Project does not exist.",
                        "issues": None,
                    }
                },
            )
        return _json_response(500, {"error": {"message": "unexpected request"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="mcp-user",
            password="mcp-pass",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIError) as excinfo:
            client.publication_readiness(PROJECT_ID)
    finally:
        client.close()

    assert not isinstance(excinfo.value, mcp_server.LabTrackerAPIAuthError)
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "not_found"
    assert str(excinfo.value) == "Project does not exist."
    assert calls == [
        ("POST", "/auth/login", None),
        (
            "GET",
            f"/projects/{PROJECT_ID}/publication-readiness",
            "Bearer token-1",
        ),
    ]


def test_authenticated_tool_requires_service_credentials_when_api_requires_auth() -> None:
    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: _json_response(401, {"error": {"message": "Missing auth"}})
        ),
    )

    with pytest.raises(mcp_server.LabTrackerAPIError, match="lt auth repair"):
        client.list_projects()

    client.close()


def test_authenticated_tool_without_credentials_can_use_auth_disabled_api() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/projects"
        assert "authorization" not in request.headers
        return _json_response(200, {"data": [{"project_id": "p1"}]})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        assert client.list_projects() == {"data": [{"project_id": "p1"}]}
    finally:
        client.close()


def test_public_health_does_not_require_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        assert "authorization" not in request.headers
        return _json_response(200, {"status": "ok"})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        assert client.health() == {"status": "ok"}
    finally:
        client.close()


def test_client_readiness_uses_service_credentials_when_configured() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/auth/login":
            return _json_response(200, {"data": {"access_token": "token-1"}})
        if request.url.path == "/readiness":
            return _json_response(200, {"status": "ok"})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="mcp-user",
            password="mcp-pass",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        assert client.readiness() == {"status": "ok"}
    finally:
        client.close()

    assert seen == [
        ("POST", "/auth/login", None),
        ("GET", "/readiness", "Bearer token-1"),
    ]


@pytest.mark.parametrize("switch", ["account", "server", "logout"])
def test_running_server_requires_restart_after_a_profile_switch(monkeypatch, tmp_path, switch):
    """A single assistant session must never span two Lab Tracker connections."""
    monkeypatch.setenv("LAB_TRACKER_MCP_TRANSPORT", "stdio")
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "config.json"
    profile = {"access_token": "lpat_original", "base_url": "http://127.0.0.1:8000"}
    path.write_text(json.dumps(profile), encoding="utf-8")
    saved = []
    reading = Event()
    resume = Event()

    def respond(_client, request):
        # Route only the HTTP boundary to a disposable service.
        if request.url.path == "/health":
            return httpx.Response(200, json={"data": {"status": "ok"}})
        assert request.url.path == "/projects"
        if request.method == "POST":
            saved.append(json.loads(request.content)["name"])
            return httpx.Response(201, json={"data": {"project_id": PROJECT_ID}})
        if not reading.is_set():
            reading.set()
            assert resume.wait(10)
        account = (
            "Original"
            if request.headers.get("authorization") == "Bearer lpat_original"
            else "Other"
        )
        return httpx.Response(200, json={"data": [{"name": account}], "meta": {"total": 1}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    results = []

    def run(server, **kwargs):
        async def call(tool, **args):
            _, body = await server.call_tool(tool, args)
            return body.get("result", body)

        async def session():
            if results:
                results.append(await call("lab_tracker_list_projects"))
                return
            original = asyncio.create_task(call("lab_tracker_list_projects"))
            try:
                assert await asyncio.to_thread(reading.wait, 10)
                if switch == "logout":
                    path.unlink()
                else:
                    if switch == "account":
                        profile["access_token"] = "lpat_replacement"
                    else:
                        profile["base_url"] = "http://127.0.0.1:9000"
                    path.write_text(json.dumps(profile), encoding="utf-8")
                after = await call("lab_tracker_list_projects")
                write = await call("lab_tracker_create_project", name="Wrong account")
            finally:
                resume.set()
            results.extend([await original, after, write])

        asyncio.run(session())

    monkeypatch.setattr(mcp_server.LabTrackerFastMCP, "run", run)
    mcp_server.main()
    first, after_switch, write = results
    assert first["data"] == [{"name": "Original"}]
    assert saved == []
    for result in (after_switch, write):
        assert result["data"] is None
        assert result["next_action"]["action"] == "restart_mcp_server"
        assert "restart" in result["error"]["message"].lower()
        assert "lpat_" not in json.dumps(result)
    if switch == "account":
        mcp_server.main()
        assert results[-1]["data"] == [{"name": "Other"}]
