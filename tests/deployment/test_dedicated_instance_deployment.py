from __future__ import annotations

import os
import subprocess

from tests.support.paths import REPO_ROOT

DEPLOYMENT_ROOT = REPO_ROOT / "deployments" / "dedicated-instance"
COMPOSE_PATH = DEPLOYMENT_ROOT / "docker-compose.yml"


def _deployment_text(relative_path: str) -> str:
    return (DEPLOYMENT_ROOT / relative_path).read_text(encoding="utf-8")


def test_dedicated_compose_is_parameterized_and_injects_one_provider() -> None:
    compose = COMPOSE_PATH.read_text(encoding="utf-8")

    assert "name: ${DEDICATED_COMPOSE_PROJECT_NAME:?" in compose
    assert "image: ${DEDICATED_IMAGE:?" in compose
    assert "\n    build:" not in compose
    assert '"127.0.0.1:${DEDICATED_HOST_PORT:?' in compose
    assert "LAB_TRACKER_APP_NAME: ${DEDICATED_APP_NAME:?" in compose
    assert "LAB_TRACKER_PUBLIC_BASE_URL: ${DEDICATED_PUBLIC_BASE_URL:?" in compose
    assert "${DEDICATED_POSTGRES_USER:?" in compose
    assert "${DEDICATED_POSTGRES_DB:?" in compose
    assert "${DEDICATED_POSTGRES_PASSWORD:?" in compose
    assert "LAB_TRACKER_GRAPH_DRAFT_PROVIDER: openai" in compose
    assert compose.count("LAB_TRACKER_OPENAI_API_KEY:") == 1
    assert "LAB_TRACKER_OPENAI_API_KEY: ${DEDICATED_OPENAI_API_KEY:?" in compose
    assert "LAB_TRACKER_OPENAI_MODEL: ${DEDICATED_OPENAI_MODEL:?" in compose
    assert (
        "LAB_TRACKER_OPENAI_REASONING_EFFORT: "
        "${DEDICATED_OPENAI_REASONING_EFFORT:?"
    ) in compose
    assert (
        "LAB_TRACKER_OPENAI_REASONING_MODE: "
        "${DEDICATED_OPENAI_REASONING_MODE:?"
    ) in compose
    assert (
        "LAB_TRACKER_OPENAI_TIMEOUT_SECONDS: "
        "${DEDICATED_OPENAI_TIMEOUT_SECONDS:?"
    ) in compose
    assert "\n    env_file:" not in compose
    assert "LAB_TRACKER_ANTHROPIC_API_KEY" not in compose
    assert "LAB_TRACKER_GOOGLE_API_KEY" not in compose
    assert "- app_data:/app/data" in compose
    assert "- postgres_data:/var/lib/postgresql/data" in compose


def test_examples_and_build_exclusions_are_generic() -> None:
    dockerignore = set(
        (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    )
    assert "/backups" in dockerignore
    assert "/deployments/dedicated-instance/.env" in dockerignore
    assert "/deployments/dedicated-instance/provider/.env" in dockerignore

    deployment_example = _deployment_text(".env.example")
    assert "DEDICATED_APP_NAME=dedicated-lab-tracker" in deployment_example
    assert "DEDICATED_PUBLIC_BASE_URL=https://lab-tracker.example.org" in (
        deployment_example
    )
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
            "git", "ls-files", "--cached", "--others", "--exclude-standard", "-z",
            "--", str(DEPLOYMENT_ROOT.relative_to(REPO_ROOT)),
        ],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True,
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
