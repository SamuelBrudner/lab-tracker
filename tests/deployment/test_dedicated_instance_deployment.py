from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from tests.deployment.compose_helpers import compose_command
from tests.support.paths import REPO_ROOT

DEPLOYMENT_ROOT = REPO_ROOT / "deployments" / "dedicated-instance"
COMPOSE_PATH = DEPLOYMENT_ROOT / "docker-compose.yml"


def _deployment_text(relative_path: str) -> str:
    return (DEPLOYMENT_ROOT / relative_path).read_text(encoding="utf-8")


@pytest.mark.docker
def test_dedicated_compose_is_parameterized_and_injects_one_provider(tmp_path) -> None:
    # Resolve only copies of the public template and examples. Neither an
    # operator's .env nor a shell override should reach this configuration.
    template = tmp_path / COMPOSE_PATH.name
    shutil.copyfile(COMPOSE_PATH, template)
    deployment = tmp_path / "deployment.env"
    provider = tmp_path / "provider.env"
    deployment.write_text(_deployment_text(".env.example"))
    provider.write_text(_deployment_text("provider/.env.example"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DEDICATED_", "COMPOSE_"))}
    env.update(
        DEDICATED_IMAGE="trial:local",
        DEDICATED_COMPOSE_PROJECT_NAME="trial-instance",
        DEDICATED_HOST_PORT="18765",
        DEDICATED_APP_NAME="Trial",
        DEDICATED_PUBLIC_BASE_URL="https://trial.invalid",
        DEDICATED_POSTGRES_USER="trialuser",
        DEDICATED_POSTGRES_PASSWORD="test-only",
        DEDICATED_POSTGRES_DB="trialdb",
        DEDICATED_OPENAI_API_KEY="trial-key",
        DEDICATED_OPENAI_MODEL="trial-model",
        DEDICATED_OPENAI_REASONING_EFFORT="high",
        DEDICATED_OPENAI_REASONING_MODE="standard",
        DEDICATED_OPENAI_TIMEOUT_SECONDS="85",
    )
    result = subprocess.run(
        [
            *compose_command(),
            "--env-file",
            deployment,
            "--env-file",
            provider,
            "-f",
            template,
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    assert config["name"] == "trial-instance"
    app = config["services"]["app"]
    database = config["services"]["postgres"]
    assert app["image"] == "trial:local" and "build" not in app
    assert app["init"] is True
    [binding] = app["ports"]
    assert binding["host_ip"] == "127.0.0.1"
    assert int(binding["published"]) == 18765
    assert binding["target"] == 8000 and binding["protocol"] == "tcp"
    settings = app["environment"]
    assert settings["LAB_TRACKER_APP_NAME"] == "Trial"
    assert settings["LAB_TRACKER_PUBLIC_BASE_URL"] == "https://trial.invalid"
    assert settings["LAB_TRACKER_GRAPH_DRAFT_PROVIDER"] == "openai"
    assert {k: v for k, v in settings.items() if k.endswith("_API_KEY")} == {
        "LAB_TRACKER_OPENAI_API_KEY": "trial-key"
    }
    for option in ("MODEL", "REASONING_EFFORT", "REASONING_MODE", "TIMEOUT_SECONDS"):
        assert settings[f"LAB_TRACKER_OPENAI_{option}"] == env[f"DEDICATED_OPENAI_{option}"]
    assert settings["LAB_TRACKER_DATABASE_URL"] == (
        "postgresql+psycopg://trialuser:test-only@postgres:5432/trialdb"
    )
    for option in ("USER", "PASSWORD", "DB"):
        assert database["environment"][f"POSTGRES_{option}"] == env[f"DEDICATED_POSTGRES_{option}"]
    for service, target in ((app, "/app/data"), (database, "/var/lib/postgresql/data")):
        [volume] = [v for v in service["volumes"] if v["target"] == target]
        assert volume["type"] == "volume" and volume["source"] in config["volumes"]


def test_examples_and_build_exclusions_are_generic() -> None:
    dockerignore = set((REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    assert "/backups" in dockerignore
    assert "/deployments/dedicated-instance/.env" in dockerignore
    assert "/deployments/dedicated-instance/provider/.env" in dockerignore

    deployment_example = _deployment_text(".env.example")
    assert "DEDICATED_APP_NAME=dedicated-lab-tracker" in deployment_example
    assert "DEDICATED_PUBLIC_BASE_URL=https://lab-tracker.example.org" in (deployment_example)
    assert "DEDICATED_POSTGRES_DB=example_lab_tracker" in deployment_example
    assert "replace-with-existing-url-safe-database-password" in deployment_example
    assert "DEDICATED_OPENAI_MODEL=" in deployment_example
    assert "DEDICATED_OPENAI_REASONING_EFFORT=" in deployment_example
    assert "DEDICATED_OPENAI_REASONING_MODE=" in deployment_example
    assert "DEDICATED_OPENAI_TIMEOUT_SECONDS=" in deployment_example

    provider_example = _deployment_text("provider/.env.example")
    assert "DEDICATED_OPENAI_API_KEY=replace-with-provider-api-key" in provider_example

    readme = _deployment_text("README.md")
    assert "only for an existing instance with exactly one running app" in readme
    # The app refuses an Alembic revision it does not know, and the previous
    # image's entrypoint already fails at `alembic upgrade head`, so once a
    # release applies a migration only the validated backup can recover.
    normalized = " ".join(readme.split())
    assert "backward-compatible" not in readme
    assert "Can't locate revision" in normalized
    assert "adds an Alembic migration" in normalized
    assert "restore the validated backup" in normalized
    assert "docs/self-hosted-operations.md#restore" in normalized
    assert "MANIFEST.sha256" in readme


def test_deployment_scripts_are_executable() -> None:
    for filename in ("backup.sh", "release.sh", "restore-smoke.sh"):
        assert os.access(DEPLOYMENT_ROOT / filename, os.X_OK)


def test_deployment_material_has_no_private_instance_identifiers() -> None:
    # Audit publishable files, including new templates, without reading ignored
    # operator credentials and private runtime configuration from this checkout.
    paths = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            str(DEPLOYMENT_ROOT.relative_to(REPO_ROOT)),
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    deployment_material = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(REPO_ROOT / name for name in paths if name)
        if path.is_file()
    ).lower()
    forbidden = (
        "mari" + "on",
        "tail" + "scale",
        "tail79" + "f9d8",
        ".ts." + "net",
        "gpt-5." + "6-sol",
        "x" + "high",
        "54" + "00",
        "127.0.0.1:81" + "00",
        "postgres_db: lab_" + "tracker",
        "postgres_user: lab_" + "tracker",
    )

    for value in forbidden:
        assert value not in deployment_material
