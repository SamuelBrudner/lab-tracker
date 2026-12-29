"""Confirm that an outbox reply identifies the saved evidence or review draft."""

from __future__ import annotations

from collections.abc import Mapping

from lab_tracker.models import NoteMetadataScalar
from lab_tracker_client.client import LTAPIError, LTRecord


def record_id(record: LTRecord | None, key: str, project_id: str | None = None) -> str:
    # A different ID on the same receipt cannot stand in for the saved record.
    value = record.get(key) if record is not None else None
    if record is None or not isinstance(value, str) or not value.strip():
        raise LTAPIError(f"Delivery could not be confirmed. The reply lacked {key}.")
    if project_id and str(record.get("project_id", project_id)).lower() != project_id.lower():
        raise LTAPIError("Delivery could not be confirmed. The reply belongs to another project.")
    return value


def note_id(
    note: LTRecord | None, project_id: str, expected: Mapping[str, NoteMetadataScalar]
) -> str:
    note_id = record_id(note, "note_id", project_id)
    # Older servers can return just an ID. When evidence fields are present,
    # a receipt for another file or run must never trigger a draft.
    metadata = note.get("metadata") if note else None
    if isinstance(metadata, Mapping):
        for key in (
            "evidence_source_provider",
            "evidence_source_external_id",
            "evidence_content_hash",
        ):
            if key in metadata and metadata[key] != expected[key]:
                raise LTAPIError("Delivery could not be confirmed. The reply names other evidence.")
    return note_id


def draft_id(draft: LTRecord, project_id: str, note_id: str) -> str:
    if draft.get("source_note_id", note_id) != note_id:
        raise LTAPIError("The draft reply belongs to a different note.")
    return record_id(draft, "change_set_id", project_id)
