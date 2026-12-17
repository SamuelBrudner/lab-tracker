from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.support.paths import REPO_ROOT

OVERLAY = REPO_ROOT / "deployments" / "shared-provider" / "docker-compose.yml"


def test_pinned_overlay_removes_builds_and_requires_one_release_image() -> None:
    compose = OVERLAY.read_text(encoding="utf-8")

    assert compose.count("image: ${LAB_TRACKER_RELEASE_IMAGE:?") == 2
    assert compose.count("build: !reset null") == 2
    assert "LAB_TRACKER_PROVIDER_ENV_FILE" in compose
    assert "LAB_TRACKER_RUNTIME_ENV_FILE" in compose
    assert compose.count("required: true") == 2
    # The overlay's MCP probe follows the configured port, like the base file.
    assert (
        'socket.create_connection(("127.0.0.1", '
        'int(os.environ.get("LAB_TRACKER_MCP_PORT", "8000")))'
    ) in compose


def test_pinned_overlay_documentation_has_fail_closed_preflight() -> None:
    readme = (OVERLAY.parent / "README.md").read_text(encoding="utf-8")

    assert "COMPOSE_FILE=" in readme
    assert "docker compose config --format json" in readme
    assert "Both `build` values must be `null`" in readme
    assert "fails before replacing a container" in readme


@pytest.mark.docker
def test_compose_merge_has_pinned_images_and_no_builds(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose is required for the merge regression test")

    provider_env = tmp_path / "provider.env"
    provider_env.write_text("LAB_TRACKER_OPENAI_API_KEY=test-only\n", encoding="utf-8")
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text(
        "LAB_TRACKER_GRAPH_DRAFT_PROVIDER=openai\n", encoding="utf-8"
    )
    release_image = "lab-tracker-primary:sha-0123456789abcdef"
    # MCP tokens are deliberately absent: resolving the overlay, including the
    # opt-in mcp profile, must not require them (the mcp entrypoint enforces
    # them when the container starts).
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("LT_MCP_", "COMPOSE_"))
    }
    environment.update(
        {
            "LAB_TRACKER_PROVIDER_ENV_FILE": str(provider_env),
            "LAB_TRACKER_RUNTIME_ENV_FILE": str(runtime_env),
            "LAB_TRACKER_RELEASE_IMAGE": release_image,
            "COMPOSE_PROFILES": "mcp",
        }
    )
    empty_dotenv = tmp_path / "empty.env"
    empty_dotenv.write_text("", encoding="utf-8")
    result = subprocess.run(
        [
            docker,
            "compose",
            "--env-file",
            str(empty_dotenv),
            "-f",
            str(REPO_ROOT / "docker-compose.yml"),
            "-f",
            str(OVERLAY),
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    services = json.loads(result.stdout)["services"]

    for service_name in ("app", "mcp"):
        assert services[service_name]["image"] == release_image
        assert "build" not in services[service_name]
    assert services["app"]["init"] is True
    assert services["mcp"]["init"] is True
    assert "/health" not in " ".join(services["mcp"]["healthcheck"]["test"])
