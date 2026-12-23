"""Locate the local Compose CLI. Configuration checks need no Docker daemon."""

import shutil

import pytest


def compose_command() -> list[str]:
    if docker := shutil.which("docker"):
        return [docker, "compose"]
    if standalone := shutil.which("docker-compose"):
        return [standalone]
    pytest.skip("Docker Compose is required to resolve docker-compose.yml")
