from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

import pytest
import yaml
from packaging.requirements import Requirement

from lab_tracker.local_filesystem_operations import (
    LOCAL_FILESYSTEM_PROTOCOL_VERSION,
    LOCAL_FILESYSTEM_REQUEST_ENV,
)
from tests.support.paths import REPO_ROOT

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised by Python 3.10 CI
    import tomli as tomllib

_POSIX_LOCAL_STORE_HEALTH_HELPER = "lab_tracker/_local_store_health_helper.py"
_WINDOWS_LOCAL_STORE_HEALTH_HELPER = "lab_tracker/_windows_local_store_health_helper.py"


def _packaged_files(package_root: Path, subdir: str) -> set[str]:
    root = package_root / subdir
    return {
        path.relative_to(package_root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    }


def _package_data_patterns() -> list[str]:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return pyproject["tool"]["setuptools"]["package-data"]["lab_tracker"]


def _package_data_matches(file_path: str, patterns: list[str]) -> bool:
    path = PurePosixPath(file_path)
    return any(path.match(pattern) for pattern in patterns)


def _isolated_helper_environment(root: Path) -> dict[str, str]:
    return _isolated_helper_environment_from_payload(
        {
            "v": LOCAL_FILESYSTEM_PROTOCOL_VERSION,
            "op": "inspect-directory",
            "candidate": os.fspath(root),
            "roots": [os.fspath(root.parent)],
        }
    )


def _isolated_helper_environment_from_payload(
    payload: dict[str, object],
) -> dict[str, str]:
    request = json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    environment = {LOCAL_FILESYSTEM_REQUEST_ENV: request}
    if os.name == "nt":
        for name, value in os.environ.items():
            if name.upper() in {"SYSTEMROOT", "WINDIR"}:
                environment[name] = value
        return environment
    if os.name == "posix":
        for name, value in os.environ.items():
            if name in {"LANG", "LC_ALL", "LC_CTYPE"}:
                environment[name] = value
    return environment


def _isolated_read_helper_environment(
    root: Path,
    candidate: Path,
    *,
    max_bytes: int,
) -> dict[str, str]:
    return _isolated_helper_environment_from_payload(
        {
            "v": LOCAL_FILESYSTEM_PROTOCOL_VERSION,
            "op": "read-file",
            "candidate": os.fspath(candidate),
            "roots": [os.fspath(root)],
            "max_bytes": max_bytes,
        }
    )


def _isolated_enumeration_helper_environment(
    operator_root: Path,
    *,
    store_root: Path | None = None,
) -> dict[str, str]:
    payload: dict[str, object] = {
        "v": LOCAL_FILESYSTEM_PROTOCOL_VERSION,
        "op": ("enumerate-registered-files" if store_root is not None else "enumerate-files"),
        "roots": [os.fspath(operator_root)],
        "target_name": "artifact.bin",
        "max_files": 4,
        "max_directories": 4,
    }
    if store_root is not None:
        payload["store_root"] = os.fspath(store_root)
    return _isolated_helper_environment_from_payload(payload)


def _build_wheel(wheelhouse: Path) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the wheel smoke test")

    # Each worker builds in a fresh source tree. Setuptools can otherwise
    # carry old files from build/lib into a wheel or race a second worker.
    source = wheelhouse / "source"
    shutil.copytree(
        REPO_ROOT / "src",
        source / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "*.pyc"),
    )
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(REPO_ROOT / name, source / name)
    subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(wheelhouse), str(source)],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    )
    return next(wheelhouse.glob("lab_tracker-*.whl"))


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _build_wheel(tmp_path_factory.mktemp("wheelhouse"))


def test_dockerfile_copy_sources_exist_in_build_context():
    """Guard against COPYing a relocated/missing path (breaks docker + Render build)."""
    dockerfile = REPO_ROOT / "Dockerfile"
    missing: list[str] = []
    for raw_line in dockerfile.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line.upper().startswith("COPY "):
            continue
        tokens = line.split()[1:]
        if any(token.startswith("--from") for token in tokens):
            continue  # multi-stage copy: source is a build stage, not the context
        sources = [token for token in tokens[:-1] if not token.startswith("--")]
        missing.extend(source for source in sources if not (REPO_ROOT / source).exists())
    assert not missing, f"Dockerfile COPYs missing build-context paths: {missing}"


def test_frontend_package_data_covers_all_bundle_files():
    package_root = REPO_ROOT / "src" / "lab_tracker"
    patterns = _package_data_patterns()

    bundle_files = _packaged_files(package_root, "frontend")
    packaged_files = {
        file_path for file_path in bundle_files if _package_data_matches(file_path, patterns)
    }

    assert packaged_files == bundle_files


@pytest.mark.slow
def test_wheel_contains_all_frontend_bundle_files(built_wheel: Path):
    package_root = REPO_ROOT / "src" / "lab_tracker"
    bundle_files = _packaged_files(package_root, "frontend")

    with zipfile.ZipFile(built_wheel) as archive:
        wheel_files = {
            name.removeprefix("lab_tracker/")
            for name in archive.namelist()
            if name.startswith("lab_tracker/frontend/") and not name.endswith("/")
        }

    assert wheel_files == bundle_files


@pytest.fixture
def installed_r_autotrack(tmp_path: Path, built_wheel: Path):
    site = tmp_path / "site"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(site)

    profile = tmp_path / ".Rprofile"
    env = {k: v for k, v in os.environ.items() if not k.startswith("LAB_TRACKER_")}
    env.update(
        PYTHONPATH=str(site),
        LAB_TRACKER_CONFIG_DIR=str(tmp_path / "lt-config"),
        R_PROFILE_USER=str(profile),
        R_LIBS_USER=str(tmp_path / "no-user-lib"),
    )
    setup = subprocess.run(
        [sys.executable, "-m", "lab_tracker_client", "setup", "autotrack", "--r", "--yes"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert setup.returncode == 0, setup.stderr
    return env, Path(json.loads(setup.stdout)["r_source"])


@pytest.mark.slow
def test_wheel_sets_up_r_autotrack_outside_the_checkout(installed_r_autotrack):
    env, source = installed_r_autotrack
    site = Path(env["PYTHONPATH"])
    profile = Path(env["R_PROFILE_USER"])
    assert source.resolve().is_relative_to(site.resolve())
    assert source.is_file() and source.stat().st_size > 0
    assert source.as_posix() in profile.read_text(encoding="utf-8")


@pytest.mark.slow
@pytest.mark.rscript
@pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript is not installed")
def test_r_starts_with_autotrack_from_installed_wheel(tmp_path, installed_r_autotrack):
    env, _ = installed_r_autotrack
    check = 'stopifnot("tools:labtracker" %in% search(), is_autotracking())'
    session = subprocess.run(
        ["Rscript", "-e", check],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert session.returncode == 0, session.stdout + session.stderr


@pytest.mark.slow
def test_wheel_installs_complete_skill_trees_without_a_checkout(
    tmp_path: Path, built_wheel: Path
) -> None:
    """Exercise importlib resources from a zipped wheel outside the repository."""
    package_root = REPO_ROOT / "src" / "lab_tracker"
    bundle_files = _packaged_files(package_root, "skill_data")
    with zipfile.ZipFile(built_wheel) as archive:
        wheel_files = {
            name.removeprefix("lab_tracker/")
            for name in archive.namelist()
            if name.startswith("lab_tracker/skill_data/") and not name.endswith("/")
        }
    assert wheel_files == bundle_files
    environment = {
        **os.environ,
        "PYTHONPATH": str(built_wheel),
        "LAB_TRACKER_SKILLS_HOME": str(tmp_path / "skills"),
    }
    script = """
import os
from pathlib import Path
import lab_tracker.skill_bundle as bundle
from lab_tracker.cli import refresh_setup_skills
assert ".whl" in bundle.__file__, bundle.__file__
resources = bundle.skill_resources()
result = refresh_setup_skills()
home = Path(os.environ["LAB_TRACKER_SKILLS_HOME"])
assert set(result.created) == {home / p for p in resources}
for path, expected in resources.items():
    assert (home / path).read_text(encoding="utf-8") == expected
assert (home / "lab-tracker/references/api.md").is_file()
assert (home / "lab-tracker-setup/SKILL.md").is_file()
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.slow
def test_wheel_contains_and_runs_isolated_local_health_helper(
    tmp_path: Path,
    built_wheel: Path,
) -> None:
    target = tmp_path / "wheel"
    with zipfile.ZipFile(built_wheel) as archive:
        assert _POSIX_LOCAL_STORE_HEALTH_HELPER in archive.namelist()
        assert _WINDOWS_LOCAL_STORE_HEALTH_HELPER in archive.namelist()
        active_helper = (
            _WINDOWS_LOCAL_STORE_HEALTH_HELPER
            if os.name == "nt"
            else _POSIX_LOCAL_STORE_HEALTH_HELPER
        )
        archive.extract(active_helper, target)

    store_root = tmp_path / "store"
    store_root.mkdir()
    helper = target / active_helper
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and wheel member
        [sys.executable, "-I", "-S", "-B", str(helper)],
        check=False,
        capture_output=True,
        env=_isolated_helper_environment(store_root),
    )

    assert completed.returncode == 0
    assert completed.stdout == b""
    assert completed.stderr == b""

    binary_payload = b"\x00\r\n\x1a\xffwheel-read"
    artifact = store_root / "artifact.bin"
    artifact.write_bytes(binary_payload)
    read_completed = subprocess.run(  # noqa: S603 - fixed interpreter and wheel member
        [sys.executable, "-I", "-S", "-B", str(helper)],
        check=False,
        capture_output=True,
        env=_isolated_read_helper_environment(
            store_root,
            artifact,
            max_bytes=len(binary_payload),
        ),
    )

    assert read_completed.returncode == 0
    assert read_completed.stdout == binary_payload
    assert read_completed.stderr == b""

    for environment in (
        _isolated_enumeration_helper_environment(store_root),
        _isolated_enumeration_helper_environment(
            store_root.parent,
            store_root=store_root,
        ),
    ):
        enumeration_completed = subprocess.run(  # noqa: S603 - fixed wheel member
            [sys.executable, "-I", "-S", "-B", str(helper)],
            check=False,
            capture_output=True,
            env=environment,
        )

        assert enumeration_completed.returncode == 0
        assert enumeration_completed.stderr == b""
        assert json.loads(enumeration_completed.stdout.decode("ascii")) == {
            "v": LOCAL_FILESYSTEM_PROTOCOL_VERSION,
            "status": "complete",
            "directories": 1,
            "candidates": [
                {
                    "root_index": 0,
                    "locator": ["artifact.bin"],
                }
            ],
        }


def test_alembic_package_data_covers_all_migration_files():
    package_root = REPO_ROOT / "src" / "lab_tracker"
    patterns = _package_data_patterns()

    migration_files = _packaged_files(package_root, "alembic")
    packaged_files = {
        file_path for file_path in migration_files if _package_data_matches(file_path, patterns)
    }

    assert packaged_files == migration_files


@pytest.mark.slow
def test_wheel_installed_migrations_can_upgrade_sqlite(tmp_path: Path, built_wheel: Path):
    target = tmp_path / "site"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(target)

    env = {
        **os.environ,
        "PYTHONPATH": str(target),
        "LAB_TRACKER_DATABASE_URL": f"sqlite+pysqlite:///{tmp_path.as_posix()}/wheel.db",
        "LAB_TRACKER_AUTH_ENABLED": "false",
        "LAB_TRACKER_ENVIRONMENT": "local",
        "LAB_TRACKER_FILE_STORAGE_PATH": str(tmp_path / "files"),
        "LAB_TRACKER_NOTE_STORAGE_PATH": str(tmp_path / "notes"),
    }
    # Run outside the checkout so an editable install cannot supply missing migrations.
    script = """
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from alembic import command
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient

import lab_tracker
from lab_tracker.app import create_app
from lab_tracker.cli import _alembic_config

assert Path(lab_tracker.__file__).is_relative_to(Path(os.environ["PYTHONPATH"]))
config = _alembic_config()
command.upgrade(config, "head")
with closing(sqlite3.connect("wheel.db")) as db:
    versions = {row[0] for row in db.execute("SELECT version_num FROM alembic_version")}
assert versions and versions == set(ScriptDirectory.from_config(config).get_heads())

with TestClient(create_app()) as client:
    response = client.post("/projects", json={"name": "From the wheel"})
    response.raise_for_status()
    project_id = response.json()["data"]["project_id"]
with TestClient(create_app()) as client:
    response = client.get("/projects/" + project_id)
    response.raise_for_status()
    assert response.json()["data"]["name"] == "From the wheel"
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env, text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.slow
def test_wheel_installed_frontend_serves_pwa_assets(tmp_path: Path, built_wheel: Path):
    target = tmp_path / "site"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(target)

    smoke_script = """
from fastapi.testclient import TestClient
from lab_tracker.app import create_app

# Static PWA assets only: skip the startup database schema check.
client = TestClient(create_app(verify_schema=False))
sw_response = client.get("/app/sw.js")
assert sw_response.status_code == 200
assert "lab-tracker-shell-" in sw_response.text
assert "/app/static/manifest.json" in sw_response.text

manifest_response = client.get("/app/static/manifest.json")
assert manifest_response.status_code == 200
manifest = manifest_response.json()
assert manifest["start_url"] == "/app/capture"
assert any(icon["src"] == "/app/static/icon-192.png" for icon in manifest["icons"])
"""
    subprocess.run(
        [sys.executable, "-c", smoke_script],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(target)},
        check=True,
        capture_output=True,
        text=True,
    )


def test_mcp_dependency_excludes_sdk_without_bundled_fastmcp() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(value) for value in project["project"]["dependencies"]]
    mcp = next(requirement for requirement in requirements if requirement.name == "mcp")
    assert "1.27.0" in mcp.specifier
    assert "1.27.2" in mcp.specifier
    assert "1.26.0" not in mcp.specifier
    assert "2.0.0" not in mcp.specifier
    assert "2.2.0" not in mcp.specifier


def test_client_toml_fallback_is_a_runtime_dependency_on_python_310() -> None:
    """``lab_tracker_client.auth`` imports ``tomli`` at module load on 3.10."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [Requirement(value) for value in project["project"]["dependencies"]]
    tomli = [requirement for requirement in requirements if requirement.name == "tomli"]

    assert len(tomli) == 1, "tomli must be a runtime dependency for Python < 3.11"
    marker = tomli[0].marker
    assert marker is not None
    assert marker.evaluate({"python_version": "3.10"})
    assert not marker.evaluate({"python_version": "3.11"})


def _ci_jobs():
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return workflow["jobs"]


def _ci_steps():
    return {name: job.get("steps", []) for name, job in _ci_jobs().items()}


def _uv_commands(steps):
    for step in steps:
        # Include multiline run blocks and leading environment assignments.
        for line in step.get("run", "").splitlines():
            match = re.match(r"^\s*(?:\w+=\S+\s+)*(uv\s+.*)", line)
            if match:
                yield step, shlex.split(match.group(1), comments=True)


def test_ci_checks_lock_freshness_before_every_locked_install() -> None:
    installing_jobs = set()
    for name, steps in _ci_steps().items():
        checked = False
        for step, command in _uv_commands(steps):
            if (
                command == ["uv", "lock", "--check"]
                and step.get("if", True) is True
                and not step.get("continue-on-error")
            ):
                checked = True
            if command[:2] == ["uv", "sync"]:
                installing_jobs.add(name)
                assert checked, f"{name} installs before checking the lock"
                assert "--frozen" in command, name
    assert "test" in installing_jobs


def test_docker_and_ci_pin_one_exact_uv_version() -> None:
    """``uv sync --frozen`` and lock handling depend on the uv release itself."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    docker_pins = re.findall(r"pip install --no-cache-dir uv==(\d+\.\d+\.\d+)\b", dockerfile)
    assert len(docker_pins) == 1, "Dockerfile must install one exact uv version"
    pip_installs = [line.strip() for line in re.findall(r"\bpip install\b[^\n\\]*", dockerfile)]
    assert pip_installs == [f"pip install --no-cache-dir uv=={docker_pins[0]}"]

    setup_steps = [
        step
        for steps in _ci_steps().values()
        for step in steps
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert setup_steps, "CI must install uv with astral-sh/setup-uv"
    for step in setup_steps:
        assert step["with"]["version"] == docker_pins[0], step


def test_render_blueprint_matches_the_image() -> None:
    blueprint = yaml.safe_load((REPO_ROOT / "render.yaml").read_text(encoding="utf-8"))
    [service] = [item for item in blueprint["services"] if item["name"] == "lab-tracker"]
    assert service["runtime"] == "docker"
    assert service["dockerContext"] == "."
    dockerfile = (REPO_ROOT / service["dockerfilePath"]).read_text(encoding="utf-8")
    assert service["healthCheckPath"] == "/health"
    assert "http://127.0.0.1:8000/health" in dockerfile

    mount = PurePosixPath(posixpath.normpath(service["disk"]["mountPath"]))
    assert mount.is_absolute() and mount != PurePosixPath("/")
    assert f"mkdir -p /app/data {mount}" in dockerfile
    assert f"chown -R labtracker:labtracker /app {mount}" in dockerfile
    environment = {var["key"]: var.get("value") for var in service["envVars"]}
    for key in (
        "LAB_TRACKER_FILE_STORAGE_PATH",
        "LAB_TRACKER_NOTE_STORAGE_PATH",
        "LAB_TRACKER_RUNTIME_ENV_DIR",
    ):
        destination = PurePosixPath(posixpath.normpath(environment[key]))
        assert mount in destination.parents, f"{key} points outside {mount}: {destination}"


def test_ci_runs_project_commands_without_relocking() -> None:
    commands = [
        command
        for steps in _ci_steps().values()
        for _, command in _uv_commands(steps)
        if command[:2] == ["uv", "run"]
    ]
    assert commands
    for command in commands:
        assert "--frozen" in command, command


def test_ci_smoke_tests_an_install_resolved_from_declared_ranges() -> None:
    """CI must run the installed entry point outside the source checkout."""
    job = _ci_jobs()["unlocked-install"]
    assert job.get("if", True) is True and not job.get("continue-on-error")
    steps = job["steps"]
    commands = [
        (step.get("working-directory"), argv)
        for step in steps
        if step.get("if", True) is True and not step.get("continue-on-error")
        for line in step.get("run", "").splitlines()
        if (argv := shlex.split(line, comments=True))
    ]
    assert all(args[:2] != ["uv", "sync"] for _, args in commands)
    python = "${RUNNER_TEMP}/unlocked/bin/python"
    install_command = (None, ["uv", "pip", "install", "--python", python, "."])
    assert install_command in commands, "Missing active installation from declared ranges"
    install = commands.index(install_command)
    outside = [args for cwd, args in commands[install + 1 :] if cwd == "${{ runner.temp }}"]
    imports = {
        name.name
        for args in outside
        if args[:2] == [python, "-c"]
        for statement in ast.parse(args[2]).body
        if isinstance(statement, ast.Import)
        for name in statement.names
    }
    assert {"lab_tracker.mcp_server", "lab_tracker.cli", "lab_tracker_client.cli"} <= imports
    for executable in ("lt", "lab-tracker", "lab_tracker"):
        assert [f"${{RUNNER_TEMP}}/unlocked/bin/{executable}", "--version"] in outside
    assert [
        python,
        "-I",
        "${GITHUB_WORKSPACE}/scripts/check_mcp_launch.py",
        "${RUNNER_TEMP}/unlocked/bin/lt-mcp",
    ] in outside


def test_dependabot_updates_python_dependencies_with_the_lockfile() -> None:
    config = yaml.safe_load((REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    ecosystems = {entry["package-ecosystem"]: entry for entry in config["updates"]}
    assert "pip" not in ecosystems
    assert any(
        rule["dependency-name"] == "mcp" and "version-update:semver-major" in rule["update-types"]
        for rule in ecosystems["uv"]["ignore"]
    )


def test_contributor_install_commands_respect_the_lockfile() -> None:
    for relative in ("README.md", "CLAUDE.md", "docs/setup.md"):
        text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        assert "uv pip install -e" not in text, relative
        assert "uv sync --frozen" in text, relative
