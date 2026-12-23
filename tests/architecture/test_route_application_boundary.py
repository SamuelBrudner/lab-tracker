"""Architecture guards for the HTTP-to-application seam."""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

from tests.support.paths import REPO_ROOT

ROUTES_ROOT = REPO_ROOT / "src/lab_tracker/routes"
FORBIDDEN_IMPORT_PREFIXES = (
    "sqlalchemy",
    "lab_tracker.db_models",
    "lab_tracker.repository",
    "lab_tracker.sqlalchemy_repository",
)
FORBIDDEN_REQUEST_STATE_ATTRIBUTES = {
    "db_session",
    "lab_tracker_repository",
}


def _route_trees() -> dict[Path, ast.Module]:
    trees = {
        path: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for path in sorted(ROUTES_ROOT.rglob("*.py"))
    }
    assert trees, f"No route modules found under {ROUTES_ROOT}"
    return trees


def test_routes_do_not_import_persistence_implementations() -> None:
    violations: list[str] = []
    for path, tree in _route_trees().items():
        for node in ast.walk(tree):
            imported_modules: list[str] = []
            if isinstance(node, ast.Import):
                imported_modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                package = ".".join(path.parent.relative_to(REPO_ROOT / "src").parts)
                module = resolve_name("." * node.level + (node.module or ""), package)
                imported_modules = [f"{module}.{alias.name}" for alias in node.names]
            for module in imported_modules:
                if module.startswith(FORBIDDEN_IMPORT_PREFIXES):
                    violations.append(f"{path}:{node.lineno}: {module}")
    assert violations == []


def test_routes_cannot_recover_raw_request_persistence_dependencies() -> None:
    violations: list[str] = []
    forbidden_helpers = {"db_session_from_request", "repository_from_request"}
    for path, tree in _route_trees().items():
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in forbidden_helpers
            ):
                violations.append(f"{path}:{node.lineno}: {node.name}")
            if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_REQUEST_STATE_ATTRIBUTES:
                violations.append(f"{path}:{node.lineno}: {node.attr}")
    assert violations == []
