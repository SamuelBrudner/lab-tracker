"""Retry a create request without adding a second record after a lost reply."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar
from uuid import UUID

from sqlalchemy.orm import Session

from lab_tracker.auth import AuthContext
from lab_tracker.db_models import CreateReceiptModel
from lab_tracker.errors import ConflictError
from lab_tracker.models import EntityType
from lab_tracker.schemas import AnalysisCreate, DatasetCreate, SessionCreate
from lab_tracker.services.base import IdempotentCreateResult
from lab_tracker.services.shared import normalize_client_capture_id

Record = TypeVar("Record")


class CreateAccess(Protocol):
    def require_project_contributor(self, project_id: UUID, *, actor: AuthContext) -> None: ...


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class CreateReceipts:
    api: CreateAccess
    session: Session
    lock_project: Callable[[UUID], None]

    def create_once(
        self,
        payload: AnalysisCreate | DatasetCreate | SessionCreate,
        *,
        actor: AuthContext,
        kind: EntityType,
        create: Callable[[], Record],
        load: Callable[[UUID], Record],
        entity_id: Callable[[Record], UUID],
    ) -> IdempotentCreateResult[Record]:
        capture_id = normalize_client_capture_id(payload.client_capture_id)
        if capture_id is None:
            return IdempotentCreateResult("created", create())

        project_id = payload.project_id
        key = _digest([str(project_id), str(actor.user_id), kind.value, capture_id])
        request_hash = _digest(payload.model_dump(mode="json", exclude={"client_capture_id"}))
        # The project lock serializes simultaneous retries. Middleware commits
        # the new record and its receipt together, or rolls back both.
        self.api.require_project_contributor(project_id, actor=actor)
        self.lock_project(project_id)
        receipt = self.session.get(CreateReceiptModel, key)
        if receipt is not None:
            # Access can change while waiting. New writes are checked again
            # by the create service, but a replay would bypass that check.
            self.api.require_project_contributor(project_id, actor=actor)
            if receipt.request_hash != request_hash:
                raise ConflictError("This client_capture_id was already used with different data.")
            # Return the current record. A retry after deletion must not recreate it.
            return IdempotentCreateResult("reused", load(receipt.entity_id))

        record = create()
        self.session.add(
            CreateReceiptModel(
                capture_key=key,
                project_id=project_id,
                request_hash=request_hash,
                entity_id=entity_id(record),
            )
        )
        return IdempotentCreateResult("created", record)
