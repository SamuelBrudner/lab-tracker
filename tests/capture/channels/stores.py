"""Register a grant for a store scan and run the configured poller."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from lab_tracker.capture_channels.dispatch import CaptureRuntime, run_due_pollers
from lab_tracker.data_store_definition import ValidatedDataStoreDefinition
from lab_tracker.models import DataStore, StoreCapability
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.store_authority import (
    bound_data_store,
    grant_payload,
)

# What a scan needs from the operator's grant: ``list`` to enumerate and
# ``bytes_by_path`` to stream a file for its SHA-256.
_SCAN_CAPABILITIES = (StoreCapability.LIST, StoreCapability.BYTES_BY_PATH)


def _insert_store(client: TestClient, store: DataStore) -> None:
    with client.app.state.db_session_factory() as session:
        SQLAlchemyLabTrackerRepository(session).data_stores.insert(store)
        session.commit()


def _register_bound_store(
    client: TestClient,
    *,
    project_id: str | None = None,
    group_id: str | None = None,
    capabilities: tuple[StoreCapability, ...] = _SCAN_CAPABILITIES,
    **fields: Any,
) -> tuple[DataStore, dict[str, object]]:
    """Insert a row bound to an operator grant; return it and that exact grant."""

    store, _registry, scope = bound_data_store(
        project_id=UUID(project_id) if project_id is not None else None,
        group_id=UUID(group_id) if group_id is not None else None,
        capabilities=capabilities,
        **fields,
    )
    _insert_store(client, store)
    grant = grant_payload(
        scope=scope,
        definition=ValidatedDataStoreDefinition.create(
            name=store.name,
            kind=store.kind,
            root=store.root,
            credential_ref=store.credential_ref,
        ),
        capabilities=capabilities,
        grant_id=str(store.authority_grant_id),
    )
    return store, grant


def _scan(runtime: CaptureRuntime) -> Any:
    [report] = run_due_pollers(runtime, trigger="test", only=["store_scans"], force=True).pollers
    return report


def _baselines(runtime: CaptureRuntime) -> dict[str, Any]:
    state = json.loads(runtime.state.path.read_text(encoding="utf-8"))
    return dict(state.get("store_scan_baselines", {}))
