"""Shared outbox for repo and HPC run events.

The adapters own identity, note text, metadata and commit-conflict handling.
Both use the same upload, deduplication, draft retry and persistence rules.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from lab_tracker.models import NoteMetadataScalar
from lab_tracker_client import outbox as _outbox
from lab_tracker_client.client import (
    EvidenceNoteIndex,
    LabTracker,
    LTConflictError,
    LTValidationError,
    declared_targets,
)
from lab_tracker_client.evidence_index import outbox_note_index
from lab_tracker_client.outbox import JsonObject
from lab_tracker_client.redaction import redact_artifact

TERMINAL_SYNC_STATES = frozenset({"synced"})


def sync_state(value: object) -> JsonObject:
    sync = value if isinstance(value, Mapping) else {}
    return {
        "status": str(sync.get("status") or "pending"),
        "attempts": int(sync.get("attempts") or 0),
        **{
            str(key): value
            for key, value in sync.items()
            if key not in {"status", "attempts"} and value is not None
        },
    }


@dataclass(frozen=True)
class RunSyncResult:
    """Result for one outbox event processed by sync."""

    action: str
    path: str
    run_id: str
    event_type: str
    note_id: str | None = None
    change_set_id: str | None = None
    reason: str = ""
    error: str = ""

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {
            "action": self.action,
            "path": self.path,
            "run_id": self.run_id,
            "event_type": self.event_type,
        }
        if self.note_id:
            payload["note_id"] = self.note_id
        if self.change_set_id:
            payload["change_set_id"] = self.change_set_id
        if self.reason:
            payload["reason"] = self.reason
        if self.error:
            payload["error"] = self.error
        return payload


class MetadataBuilder(Protocol):
    def __call__(
        self,
        event: Mapping[str, Any],
        *,
        source_uri: str,
        source_external_id: str,
        content_hash: str,
    ) -> dict[str, NoteMetadataScalar]: ...


@dataclass
class RunSync:
    client: LabTracker
    dry_run: bool
    request_draft: bool
    note_indexes: dict[str, EvidenceNoteIndex] = field(default_factory=dict, init=False)

    def drain(
        self,
        directory: Path,
        *,
        command: str,
        read_event: Callable[[Path], JsonObject],
        process: Callable[[Path, JsonObject], RunSyncResult],
        limit: int | None,
    ) -> JsonObject:
        def actionable(event: JsonObject) -> bool:
            sync = event.get("sync", {})
            needs_draft = (
                self.request_draft and sync.get("note_id") and not sync.get("change_set_id")
            )
            return sync.get("status") not in TERMINAL_SYNC_STATES or bool(needs_draft)

        def _skipped(path: Path, event: JsonObject) -> JsonObject:
            sync = event.get("sync", {})
            return RunSyncResult(
                action="skipped",
                path=str(path),
                run_id=str(event["run_id"]),
                event_type=str(event["event_type"]),
                note_id=optional_str(sync.get("note_id")),
                change_set_id=optional_str(sync.get("change_set_id")),
                reason="already_synced",
            ).to_dict()

        def _failed(path: Path, event: JsonObject, exc: Exception) -> JsonObject:
            if not self.dry_run:
                record_failure(path, event, str(exc))
            return RunSyncResult(
                action="failed",
                path=str(path),
                run_id=str(event["run_id"]),
                event_type=str(event["event_type"]),
                error=str(exc),
            ).to_dict()

        return _outbox.drain_outbox(
            outbox=directory,
            command=command,
            dry_run=self.dry_run,
            request_draft=self.request_draft,
            limit=limit,
            read_event=read_event,
            is_actionable=actionable,
            process=lambda path, event: process(path, event).to_dict(),
            on_skipped=_skipped,
            on_failure=_failed,
        )

    def sync_note(
        self,
        path: Path,
        event: JsonObject,
        *,
        evidence: str,
        source_external_id: str,
        capture_id: str,
        metadata_builder: MetadataBuilder,
        on_conflict: Callable[[LTConflictError], RunSyncResult] | None = None,
    ) -> RunSyncResult:
        evidence_bytes = evidence.encode("utf-8")
        content_hash = hashlib.sha256(evidence_bytes).hexdigest()
        metadata = metadata_builder(
            event,
            source_uri=path.as_uri(),
            source_external_id=source_external_id,
            content_hash=content_hash,
        )
        note_id = optional_str(event.get("sync", {}).get("note_id"))
        project_id = str(event["project_id"])
        action = "synced"
        reason = ""
        if not note_id:
            index = outbox_note_index(
                self.client,
                self.note_indexes,
                project_id=project_id,
                outbox=path.parent,
                dry_run=self.dry_run,
            )
            evidence_key = (
                str(metadata["evidence_source_provider"]),
                str(metadata["evidence_source_external_id"]),
                str(metadata["evidence_content_hash"]),
            )
            note = index.get(evidence_key)
            if self.dry_run:
                return RunSyncResult(
                    action="skipped",
                    path=str(path),
                    run_id=str(event["run_id"]),
                    event_type=str(event["event_type"]),
                    reason="dry_run",
                )
            if note is None:
                try:
                    note = self.client._upload_note_file_payload(
                        project_id=project_id,
                        path=path.with_suffix(".md"),
                        payload=evidence_bytes,
                        metadata=metadata,
                        status="staged",
                        content_type="text/markdown",
                        client_capture_id=capture_id,
                        targets=declared_targets(
                            question_id=optional_str(event.get("question_id")),
                            dataset_ids=event["dataset_ids"],
                        ),
                    )
                except LTConflictError as exc:
                    if on_conflict is None:
                        raise
                    return on_conflict(exc)
                index[evidence_key] = note
                action = "imported"
            else:
                action = "skipped"
                reason = "duplicate"
            note_id = str(note.id)
        change_set_id = optional_str(event.get("sync", {}).get("change_set_id"))
        draft_error = ""
        if self.request_draft and note_id and not change_set_id and not self.dry_run:
            try:
                draft = self.client.create_analysis_graph_draft(note_id)
                change_set_id = str(draft.id)
            except Exception as exc:  # noqa: BLE001 - evidence synced; draft can retry later.
                draft_error = str(exc)
        if not self.dry_run:
            record_success(
                path,
                event,
                note_id=note_id,
                change_set_id=change_set_id,
                draft_error=draft_error,
            )
        return RunSyncResult(
            action=action,
            path=str(path),
            run_id=str(event["run_id"]),
            event_type=str(event["event_type"]),
            note_id=note_id,
            change_set_id=change_set_id,
            reason=reason,
            error=draft_error,
        )


def record_success(
    path: Path,
    event: JsonObject,
    *,
    note_id: str | None,
    change_set_id: str | None,
    draft_error: str,
    reason: str = "",
) -> None:
    sync = dict(event.get("sync") or {})
    sync.update(
        {
            "status": "synced",
            "note_id": note_id,
            "synced_at": utc_now(),
            "last_error": draft_error or None,
            "reason": reason or None,
        }
    )
    if change_set_id:
        sync["change_set_id"] = change_set_id
    if draft_error:
        sync["last_draft_error"] = draft_error
    else:
        sync.pop("last_draft_error", None)
    event["sync"] = {key: value for key, value in sync.items() if value is not None}
    _outbox.write_json_atomic(path, event)


def record_failure(path: Path, event: JsonObject, error: str) -> None:
    sync = dict(event.get("sync") or {})
    sync.update(
        {
            "status": "failed",
            "attempts": int(sync.get("attempts") or 0) + 1,
            "last_error": error,
            "last_attempted_at": utc_now(),
        }
    )
    event["sync"] = sync
    _outbox.write_json_atomic(path, event)


def outbox_status(
    directory: str | Path, read_event: Callable[[Path], JsonObject], *, include_reason: bool = False
) -> JsonObject:
    events: list[JsonObject] = []
    counts: dict[str, int] = {}
    unreadable = 0
    for path in _outbox.list_event_files(directory):
        try:
            event = read_event(path)
        except Exception as exc:  # noqa: BLE001 - surface, don't abort status.
            unreadable += 1
            events.append({"path": str(path), "sync_status": "unreadable", "last_error": str(exc)})
            continue
        sync = event["sync"]
        status = sync["status"]
        counts[status] = counts.get(status, 0) + 1
        events.append(
            {
                "path": str(path),
                "run_id": event["run_id"],
                "event_type": event["event_type"],
                "event_id": event["event_id"],
                "project_id": event["project_id"],
                "sync_status": status,
                "note_id": sync.get("note_id"),
                "change_set_id": sync.get("change_set_id"),
                **({"sync_reason": sync.get("reason")} if include_reason else {}),
                "last_error": sync.get("last_error"),
            }
        )
    return {
        "outbox": str(Path(directory).expanduser().resolve()),
        "total": len(events),
        "pending": counts.get("pending", 0),
        "failed": counts.get("failed", 0),
        "synced": counts.get("synced", 0),
        "quarantined": _outbox.count_quarantined(directory),
        "unreadable": unreadable,
        "skipped_commits": _outbox.count_skipped_commits(directory),
        "events": events,
    }


def _event_identity(event: Mapping[str, Any]) -> tuple[object, ...]:
    return event["project_id"], event["run_id"], event["event_type"], event["event_id"]


def _cluster_event_identity(event: Mapping[str, Any]) -> tuple[object, ...]:
    scheduler = event.get("scheduler")
    cluster = scheduler.get("cluster") if isinstance(scheduler, Mapping) else None
    return (*_event_identity(event), str(cluster or "cluster"))


def event_path(event: Mapping[str, Any], outbox: str | Path) -> Path:
    run_id = safe_path_part(str(event["run_id"]))
    event_type = safe_path_part(str(event["event_type"]))
    event_id = safe_path_part(str(event["event_id"]))
    legacy = Path(outbox).expanduser().resolve() / f"{run_id}.{event_type}.{event_id}.json"
    if "scheduler" in event:
        # Like the server's HPC capture ID, job names are local to a cluster.
        return _outbox.scoped_event_path(
            legacy, event, _cluster_event_identity, previous_identity=_event_identity
        )
    return _outbox.scoped_event_path(legacy, event, _event_identity)


def write_event(payload: JsonObject, outbox_path: str | Path) -> Path:
    path = event_path(payload, outbox_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        _outbox.write_json_atomic(path, payload)
    return path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def artifact_payload(value: Mapping[str, Any]) -> JsonObject:
    if not isinstance(value, Mapping):
        raise LTValidationError("artifact entries must be JSON objects.")
    value = redact_artifact(value)
    uri = optional_str(value.get("uri"))
    title = optional_str(value.get("title"))
    return {
        "uri": uri or "",
        "kind": optional_str(value.get("kind")) or "file",
        "title": title or (Path(uri).name if uri else "artifact"),
        "summary": optional_str(value.get("summary")) or "",
        **{key: value[key] for key in ("content_hash", "size_bytes") if value.get(key) is not None},
    }


def client_capture_id(value: str) -> str:
    if len(value) <= 120:
        return value
    suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{value[:104]}:{suffix}"


def string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if not isinstance(value, Sequence):
        raise LTValidationError("Expected a list of strings.")
    return [str(item) for item in value if str(item).strip()]


def json_mapping(value: Any) -> JsonObject:
    if not isinstance(value, Mapping):
        raise LTValidationError("Expected a JSON object.")
    return {str(key): _json_value(item) for key, item in value.items() if item is not None}


def _json_value(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return json_mapping(value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_value(item) for item in value]
    return str(value)


def optional_str(value: Any) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def non_empty(value: str, field_name: str = "value") -> str:
    cleaned = str(value).strip()
    if not cleaned:
        raise LTValidationError(f"{field_name} must not be empty.")
    return cleaned


def safe_path_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    return cleaned.strip(".-") or "event"


def append_context(lines: list[str], payload: JsonObject) -> None:
    lines.extend(["", "## Research Context", f"- Project: `{payload['project_id']}`"])
    if payload.get("question_id"):
        lines.append(f"- Candidate question: `{payload['question_id']}`")
    if payload["dataset_ids"]:
        dataset_ids = ", ".join(f"`{item}`" for item in payload["dataset_ids"])
        lines.append(f"- Candidate datasets: {dataset_ids}")
    if payload["tags"]:
        lines.append(f"- Tags: {', '.join(payload['tags'])}")
    if payload["artifacts"]:
        lines.extend(["", "## Artifact Pointers"])
        for artifact in payload["artifacts"]:
            label = artifact.get("title") or artifact.get("uri") or "artifact"
            lines.append(f"- {label}")
            for key in ("kind", "uri", "summary", "content_hash", "size_bytes"):
                if artifact.get(key) is not None:
                    lines.append(f"  - {key}: {artifact[key]}")
