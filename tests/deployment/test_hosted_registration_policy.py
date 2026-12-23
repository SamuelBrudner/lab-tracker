"""Hosted templates keep public signup and first-admin token disclosure off."""

from __future__ import annotations

import os

import pytest
import yaml
from dotenv import dotenv_values

from lab_tracker.config import Settings
from tests.support.paths import REPO_ROOT

_REGISTRATION = "LAB_TRACKER_AUTH_PUBLIC_VIEWER_REGISTRATION_ENABLED"
_DISCLOSURE = "LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN_DISCLOSURE"


@pytest.mark.parametrize(
    "path", [".env.example", "deployments/shared-provider/runtime.env.example"]
)
def test_example_environments_disable_public_signup(path):
    values = dotenv_values(REPO_ROOT / path, interpolate=False)
    assert values[_REGISTRATION] == "false"


@pytest.mark.parametrize(
    "path", ["render.yaml", "deployments/dedicated-instance/docker-compose.yml"]
)
def test_hosted_app_disables_signup_and_never_shows_the_first_admin_token(path, monkeypatch):
    services = yaml.safe_load((REPO_ROOT / path).read_text(encoding="utf-8"))["services"]
    if path == "render.yaml":
        (app,) = [
            item for item in services if item["type"] == "web" and item["name"] == "lab-tracker"
        ]
        environment = {item["key"]: item["value"] for item in app["envVars"] if "value" in item}
    else:
        environment = services["app"]["environment"]

    for key in list(os.environ):
        if key.upper().startswith("LAB_TRACKER_"):
            monkeypatch.delenv(key)
    for key in ("LAB_TRACKER_ENVIRONMENT", _REGISTRATION, _DISCLOSURE):
        monkeypatch.setenv(key, str(environment[key]))
    settings = Settings(_env_file=None, auth_secret_key="strong-production-secret")
    assert settings.is_public_viewer_registration_enabled() is False
    assert settings.effective_bootstrap_admin_token_disclosure() == "never"
