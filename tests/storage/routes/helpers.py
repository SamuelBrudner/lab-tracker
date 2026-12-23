from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

from starlette.testclient import TestClient

from lab_tracker.bounded_subprocess import BoundedSubprocessExecutor
from lab_tracker.local_filesystem_authority import LocalFilesystemAuthority
from lab_tracker.local_filesystem_operations import BoundedLocalFilesystemOperations
from lab_tracker.local_store_health import LocalStoreHealthProbe
from lab_tracker.models import DataStore, StoreKind
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from lab_tracker.store_health import (
    CachedStoreHealthProbe,
)
from tests.support.api import TEST_STORE_AUTHORITY_GRANT_ID
from tests.support.project_graph import create_project as create_project


def install_local_health(client: TestClient, allowed_root: Path) -> None:
    operations = BoundedLocalFilesystemOperations(
        authority=LocalFilesystemAuthority.from_roots([allowed_root]),
        executor=BoundedSubprocessExecutor(),
    )
    client.app.state.store_health_checker = CachedStoreHealthProbe(
        LocalStoreHealthProbe(
            inspector=operations,
        )
    )


def store_payload(project_id: str, **overrides) -> dict:
    payload = {
        "project_id": project_id,
        "name": "lab-onedrive",
        "kind": "onedrive",
        "root": "/OneDrive/experiments",
        "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        "is_default": True,
    }
    payload.update(overrides)
    if "credential_ref" not in overrides:
        payload["credential_ref"] = (
            "onedrive-remote" if payload["kind"] == "onedrive" else None
        )
    return payload


def create_group(client: TestClient, headers: dict[str, str], name: str) -> str:
    response = client.post("/groups", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["group_id"]


def data_store_not_found_body() -> dict[str, object]:
    return {
        "error": {
            "code": "not_found",
            "message": "Data store does not exist.",
            "issues": None,
        }
    }


def seed_legacy_data_store(
    client: TestClient,
    *,
    project_id: str,
    name: str,
    kind: StoreKind,
    root: str,
    endpoint: str | None = None,
    credential_ref: str | None = None,
) -> str:
    """Persist one pre-validation row without routing through create semantics."""

    store = DataStore(
        store_id=uuid4(),
        project_id=UUID(project_id),
        name=name,
        kind=kind,
        root=root,
        endpoint=endpoint,
        credential_ref=credential_ref,
    )
    with client.app.state.db_session_factory() as session:
        repository = SQLAlchemyLabTrackerRepository(session)
        repository.data_stores.insert(store)
        session.commit()
    return str(store.store_id)
