"""Generic offline-first watch-folder capture helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lab_tracker.file_watch import (
    FileFingerprint,
    NotRegularFileError,
    OversizeFileError,
    WatchRootSymlinkError,
    absolute_path_keeping_name,
    fingerprint_within_root,
    open_regular_file,
    open_regular_file_within,
    resolve_watch_root,
)
from lab_tracker.file_watch import (
    discover_files as _discover_files,
)
from lab_tracker.file_watch import (
    file_sha256 as _file_sha256,
)
from lab_tracker.file_watch import (
    is_hidden_relative as _is_hidden_relative,
)
from lab_tracker.file_watch import (
    local_folder_external_id as _local_folder_external_id,
)
from lab_tracker.file_watch import (
    matches_any as _matches_any,
)
from lab_tracker.file_watch import (
    stable_file_fingerprint as _stable_file_fingerprint,
)
from lab_tracker.models import NoteMetadataScalar
from lab_tracker_client import outbox as _outbox
from lab_tracker_client.client import (
    CAPTURE_HOST_METADATA_KEYS,
    DECLARED_TARGET_SOURCE_CONFIG_DEFAULT,
    DECLARED_TARGET_SOURCE_EXPLICIT,
    DECLARED_TARGET_SOURCE_KEY,
    EntityRef,
    EvidenceNoteIndex,
    LabTracker,
    LTAPIError,
    LTRecord,
    LTValidationError,
    build_evidence_metadata,
    capture_host_metadata,
    declared_targets,
)
from lab_tracker_client.evidence_index import outbox_note_index
from lab_tracker_client.format_sniffers import watch_format_fields
from lab_tracker_client.redaction import (
    REDACTED,
    looks_secret_name,
    redact_artifact,
    redact_capture_text,
)
from lab_tracker_client.session_context import (
    find_session_link_code,
    read_active_session,
    session_id_from_reference,
    session_target,
)
from lab_tracker_client.transport import MAX_UPLOAD_BYTES

CONFIG_VERSION = 1
EVENT_VERSION = 1
CONFIG_DIR_NAME = ".lab-tracker"
LT_IDS_FILENAME = "lt_ids.json"
# How a watched file's session was resolved (recorded as source.session_source).
SESSION_SOURCE_CONFIG = "config"
SESSION_SOURCE_PATH = "path"
SESSION_SOURCE_ACTIVE = "active"
# Event source keys that let the sync verify an active-session target against
# the project the event is filed into (see session_context.session_target).
SESSION_CONTEXT_KEY = "session_context"
SESSION_PROJECT_ID_KEY = "session_project_id"
DEFAULT_CONFIG_RELATIVE_PATH = Path(".lab-tracker") / "watch.json"
DEFAULT_OUTBOX = ".lab-tracker/outbox/watch"
DEFAULT_MANIFEST_PATTERN = "lab-tracker-evidence.json"
WATCH_EVIDENCE_ADAPTER = "lt-watch"
SINK_STAGED_NOTE = "staged-note"
SINK_ACQUISITION_OUTPUT = "acquisition-output"
ALLOWED_SINKS = {SINK_STAGED_NOTE, SINK_ACQUISITION_OUTPUT}
MODE_MANIFEST = "manifest"
MODE_FILES = "files"
ALLOWED_MODES = {MODE_MANIFEST, MODE_FILES}
STALE_SYNC_STATE = "stale"
# Terminal states are never re-processed by ``lt watch sync`` and never spend
# its ``--limit`` budget. ``stale`` is terminal: the event's source file or
# manifest no longer matches what was scanned, so re-checking it can only fail
# again (or, worse, keep consuming the limit ahead of pending captures).
# Retry policy for stale events: the next ``lt watch scan`` (also run by
# ``lt watch run``) either captures changed content as a *new* event, or, when
# the source again matches the stale event's content hash (for example a file
# that was only touched, or finished settling), re-arms that same event back to
# ``pending`` with the fresh fingerprint.
TERMINAL_SYNC_STATES = {"synced", STALE_SYNC_STATE}
# Reserved payload key: an ISO-8601 time before which a sync leaves a pending
# event queued (a notebook's day page waits for its local day to end, so the
# day's saves keep replacing it). Reported as skipped with NOT_DUE_REASON.
DELIVER_AFTER_KEY = "deliver_after"
NOT_DUE_REASON = "not_due"
# Event source keys naming the local file a sync re-reads and, for a staged
# note, uploads. Only a scan of that file records them: a manifest is a summary
# that points at outputs, so these keys in a manifest's ``source`` are dropped
# rather than letting whoever can write the manifest pick what is uploaded.
FILE_IDENTITY_SOURCE_KEYS = frozenset(
    {"path", "root", "root_uri", "relative_path", "content_hash", "size_bytes", "mtime"}
)
# A manifest is a small JSON summary; a larger one (or a sparse file named
# like one) is refused before it is read into memory.
MAX_MANIFEST_BYTES = 8 * 1024 * 1024

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class FileObservation:
    """Root-relative file facts used by staged-note and acquisition sinks."""

    path: Path
    root: Path
    relative_path: str
    source_uri: str
    source_external_id: str
    content_hash: str
    size_bytes: int
    mtime: float


@dataclass
class WatchConfig:
    """Configuration for generic watch-folder capture."""

    project_id: str | None = None
    outbox: str = DEFAULT_OUTBOX
    watches: list[JsonObject] = field(default_factory=list)
    version: int = CONFIG_VERSION
    config_path: Path | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {
            "version": self.version,
            "outbox": self.outbox,
            "watches": list(self.watches),
        }
        if self.project_id:
            payload["project_id"] = self.project_id
        return payload

    def checkout_root(self) -> Path:
        """The checkout this config belongs to (parent of its .lab-tracker/)."""

        if self.config_path is None:
            return Path.cwd().resolve()
        parent = self.config_path.parent
        return (parent.parent if parent.name == CONFIG_DIR_NAME else parent).resolve()

    def outbox_path(self) -> Path:
        override = os.getenv("LAB_TRACKER_WATCH_OUTBOX")
        configured = Path(override or self.outbox).expanduser()
        if configured.is_absolute():
            return configured.resolve()
        return (self.checkout_root() / configured).resolve()

    def watch_root(self, value: str) -> Path:
        """Anchor saved paths without following a symlink at the root itself."""
        return self.checkout_root() / Path(value).expanduser()


@dataclass(frozen=True)
class WatchSyncResult:
    """Result for one watch outbox event processed by sync."""

    action: str
    path: str
    event_id: str
    capture_id: str
    sink: str
    note_id: str | None = None
    output_id: str | None = None
    change_set_id: str | None = None
    reason: str = ""
    error: str = ""

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {
            "action": self.action,
            "path": self.path,
            "event_id": self.event_id,
            "capture_id": self.capture_id,
            "sink": self.sink,
        }
        if self.note_id:
            payload["note_id"] = self.note_id
        if self.output_id:
            payload["output_id"] = self.output_id
        if self.change_set_id:
            payload["change_set_id"] = self.change_set_id
        if self.reason:
            payload["reason"] = self.reason
        if self.error:
            payload["error"] = self.error
        return payload


def default_config_path(start: str | Path | None = None) -> Path:
    return (Path(start or Path.cwd()).expanduser().resolve() / DEFAULT_CONFIG_RELATIVE_PATH)


def find_config_path(start: str | Path | None = None) -> Path | None:
    env_path = os.getenv("LAB_TRACKER_WATCH_CONFIG")
    if env_path:
        return Path(env_path).expanduser().resolve()
    cursor = Path(start or Path.cwd()).expanduser().resolve()
    if cursor.is_file():
        cursor = cursor.parent
    for parent in (cursor, *cursor.parents):
        candidate = parent / DEFAULT_CONFIG_RELATIVE_PATH
        if candidate.exists():
            return candidate
    return None


def init_config(
    *,
    project_id: str | None = None,
    outbox: str = DEFAULT_OUTBOX,
    watches: Sequence[Mapping[str, Any]] | None = None,
    config_path: str | Path | None = None,
    force: bool = False,
) -> WatchConfig:
    path = Path(config_path).expanduser().resolve() if config_path else default_config_path()
    if path.exists() and not force:
        raise LTValidationError(f"Watch config already exists: {path}")
    config = WatchConfig(
        project_id=_optional_str(project_id),
        outbox=_non_empty(outbox, "outbox"),
        watches=[_watch_config_payload(item) for item in watches or []],
        config_path=path,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(path, config.to_dict())
    config.outbox_path().mkdir(parents=True, exist_ok=True)
    return config


def add_watch(
    *,
    root: str,
    mode: str = MODE_FILES,
    sink: str = SINK_STAGED_NOTE,
    include: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    name: str | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    session_id: str | None = None,
    tags: Sequence[str] | None = None,
    config_path: str | Path | None = None,
    dry_run: bool = False,
) -> JsonObject:
    """Append a validated watch entry to watch.json, creating the config if absent.

    A malformed existing config raises rather than being silently recreated;
    an exact-duplicate entry is a no-op reported as ``unchanged``.
    """

    path = Path(config_path).expanduser().resolve() if config_path else find_config_path()
    created_config = False
    if path is not None and path.exists():
        config = load_config(config_path=path)
    else:
        path = path or default_config_path()
        config = WatchConfig(config_path=path)
        created_config = True
    entry: JsonObject = {
        "root": _non_empty(root, "root"),
        "mode": mode,
        "sink": sink,
    }
    if include:
        entry["include"] = _string_list(include)
    if exclude:
        entry["exclude"] = _string_list(exclude)
    if name:
        entry["name"] = name
    if project_id:
        entry["project_id"] = project_id
    if question_id:
        entry["question_id"] = question_id
    if session_id:
        entry["session_id"] = session_id
    if tags:
        entry["tags"] = _string_list(tags)
    entry = _watch_config_payload(entry)
    if entry["sink"] == SINK_ACQUISITION_OUTPUT and not entry.get("session_id"):
        raise LTValidationError("acquisition-output watches require --session.")
    action = "unchanged" if entry in config.watches else "added"
    if action == "added":
        config.watches.append(entry)
    if not dry_run and (action == "added" or created_config):
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(path, config.to_dict())
        config.outbox_path().mkdir(parents=True, exist_ok=True)
    return {
        "command": "watch-add",
        "config": str(path),
        "created_config": created_config,
        "action": action,
        "watch": entry,
        "watches": list(config.watches),
        "dry_run": dry_run,
    }


def remove_watch(
    *,
    root: str,
    config_path: str | Path | None = None,
    dry_run: bool = False,
) -> JsonObject:
    """Remove watch entries whose root matches ``root`` (literally or resolved)."""

    config = load_config(config_path=config_path)
    target = _comparable_root(config.watch_root(root))
    kept: list[JsonObject] = []
    removed: list[JsonObject] = []
    for entry in config.watches:
        entry_root = str(entry.get("root") or "")
        if entry_root == root or _comparable_root(config.watch_root(entry_root)) == target:
            removed.append(entry)
        else:
            kept.append(entry)
    if not removed:
        raise LTValidationError(f"No watch entry matches root: {root}")
    config.watches = kept
    if not dry_run:
        _write_json_atomic(config.config_path, config.to_dict())
    return {
        "command": "watch-remove",
        "config": str(config.config_path),
        "removed": removed,
        "watches": kept,
        "dry_run": dry_run,
    }


def _comparable_root(value: Path) -> str:
    # normcase folds case and separators on Windows (resolve() preserves the
    # typed case for paths that no longer exist on disk) and is a no-op on
    # POSIX, so removing a watch for a deleted folder still matches.
    try:
        return os.path.normcase(str(value.resolve()))
    except OSError:
        return os.path.normcase(str(value))


def load_config(
    *,
    config_path: str | Path | None = None,
    start: str | Path | None = None,
) -> WatchConfig:
    path = Path(config_path).expanduser().resolve() if config_path else find_config_path(start)
    if path is None or not path.exists():
        raise LTValidationError(
            "Watch config not found. Run 'lt watch init' or set LAB_TRACKER_WATCH_CONFIG."
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LTValidationError(f"Watch config is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise LTValidationError("Watch config must be a JSON object.")
    config = WatchConfig(
        project_id=_optional_str(payload.get("project_id")),
        outbox=_non_empty(str(payload.get("outbox") or DEFAULT_OUTBOX), "outbox"),
        watches=[_watch_config_payload(item) for item in payload.get("watches") or []],
        version=int(payload.get("version") or CONFIG_VERSION),
        config_path=path,
    )
    if config.version != CONFIG_VERSION:
        raise LTValidationError(
            f"Unsupported watch config version {config.version}; expected {CONFIG_VERSION}."
        )
    return config


def file_sha256(path: str | Path, *, chunk_size: int = 1024 * 1024) -> str:
    return _file_sha256(path, chunk_size=chunk_size)


def stable_file_fingerprint(
    path: str | Path, *, root: str | Path | None = None
) -> FileFingerprint | None:
    return _stable_file_fingerprint(path, root=root)


def discover_files(
    root: str | Path,
    *,
    include_patterns: Sequence[str] | None = None,
    exclude_patterns: Sequence[str] | None = None,
    ignore_hidden: bool = True,
) -> list[Path]:
    try:
        return _discover_files(
            root,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            ignore_hidden=ignore_hidden,
            refuse_symlinked_root=True,
        )
    except ValueError as exc:
        raise LTValidationError(str(exc)) from exc


def watch_root_path(root: str | Path) -> Path:
    """The absolute path of a watch root (parents resolved, its own name kept).

    A root that is itself a symlink is refused: following it would let
    whoever can replace the watched file or folder point the watch elsewhere.
    """

    try:
        return resolve_watch_root(root)
    except WatchRootSymlinkError as exc:
        raise LTValidationError(str(exc)) from exc


def observe_file(
    path: str | Path,
    *,
    root: str | Path,
    source_external_id: str | None = None,
    within_root: bool = False,
    max_bytes: int | None = None,
) -> FileObservation:
    """Fingerprint ``path`` and describe it relative to ``root``.

    With ``within_root`` (a watch scan) ``root`` must not be a symlink and
    the file must be the root or lie below it. It is hashed without following
    a symlink at or below the root, so a link swapped in after discovery, at
    any path component or as the root itself, is refused rather than followed
    out; ``max_bytes`` then refuses a larger file before it is hashed.
    """

    if within_root:
        resolved_root = watch_root_path(root)
        resolved_path = absolute_path_keeping_name(path)
        try:
            fingerprint = fingerprint_within_root(resolved_root, resolved_path, max_bytes=max_bytes)
        except PermissionError as exc:
            raise LTValidationError(
                f"permission denied reading watched file: {resolved_path} ({exc.strerror or exc})"
            ) from exc
        except OversizeFileError as exc:
            raise LTValidationError(
                f"watched file is {exc.size_bytes} bytes, over the {exc.limit}-byte "
                f"upload limit for a staged note: {resolved_path}"
            ) from exc
    else:
        resolved_root = Path(root).expanduser().resolve()
        resolved_path = Path(path).expanduser().resolve()
        fingerprint = stable_file_fingerprint(resolved_path)
    if fingerprint is None:
        raise LTValidationError(
            f"file is missing, not a regular file inside the watch root, or still changing: "
            f"{resolved_path}"
            if within_root
            else f"file is not stable enough to capture: {resolved_path}"
        )
    relative_path = _relative_posix(resolved_path, resolved_root)
    return FileObservation(
        path=resolved_path,
        root=resolved_root,
        relative_path=relative_path,
        source_uri=resolved_path.as_uri(),
        source_external_id=source_external_id
        or local_folder_external_id(resolved_root, relative_path),
        content_hash=fingerprint.checksum,
        size_bytes=fingerprint.size_bytes,
        mtime=fingerprint.mtime,
    )


@dataclass(frozen=True)
class SessionResolution:
    """The session a watched file belongs to, and the event source keys saying how."""

    session_id: str | None
    source_fields: dict[str, str]


def resolve_session_for_path(
    observation: FileObservation,
    *,
    session_id: str | None = None,
    checkout: Path | None = None,
) -> SessionResolution:
    """Pick the session a watched file belongs to, and say how it was found.

    Precedence: an explicit ``--session`` (UUID or link code), then an
    ``LT-``-prefixed session link code in the root folder name or the
    root-relative path (a folder named for the session claims everything
    inside it), then the checkout's active session from ``lt session use``.
    ``source_fields`` records ``session_source`` (``"config"``, ``"path"`` or
    ``"active"``) and, for an active session, what the sync needs to verify it.
    """

    explicit = session_id_from_reference(session_id)
    if explicit:
        return SessionResolution(explicit, {"session_source": SESSION_SOURCE_CONFIG})
    haystack = f"{observation.root.name}/{observation.relative_path}"
    found = find_session_link_code(haystack)
    if found is not None:
        return SessionResolution(found[1], {"session_source": SESSION_SOURCE_PATH})
    active = read_active_session(checkout or observation.root)
    if active and active.get("session_id"):
        return SessionResolution(str(active["session_id"]), active_session_source(active))
    return SessionResolution(None, {})


def active_session_source(active: Mapping[str, Any] | None) -> dict[str, str]:
    """Event source keys for a session taken from the active context.

    The sync re-checks the session against the project the event is filed
    into (:func:`session_target`), so the context's origin and recorded
    project travel with the queued event.
    """

    if not active or not active.get("session_id"):
        return {}
    fields = {
        "session_source": SESSION_SOURCE_ACTIVE,
        SESSION_CONTEXT_KEY: str(active.get("source") or ""),
    }
    if active.get("project_id"):
        fields[SESSION_PROJECT_ID_KEY] = str(active["project_id"])
    return fields


def event_from_file(
    config: WatchConfig,
    path: str | Path,
    *,
    root: str | Path,
    sink: str = SINK_STAGED_NOTE,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    session_id: str | None = None,
    source_provider: str = "local-folder",
    adapter: str = "lt-watch-files",
    capture_kind: str | None = None,
    title: str | None = None,
    status: str = "staged",
) -> JsonObject:
    resolved_sink = _sink(sink)
    # A staged note uploads the file, so one over the upload limit is refused
    # before it is hashed (a sparse multi-GB file would stall every scan).
    # Session outputs are only registered, so large ones are hashed as usual.
    observation = observe_file(
        path,
        root=root,
        within_root=True,
        max_bytes=MAX_UPLOAD_BYTES if resolved_sink == SINK_STAGED_NOTE else None,
    )
    resolved_capture_kind = capture_kind or (
        "acquisition_output" if resolved_sink == SINK_ACQUISITION_OUTPUT else "file"
    )
    session = resolve_session_for_path(
        observation, session_id=session_id, checkout=config.checkout_root()
    )
    return make_event(
        capture_id=observation.source_external_id,
        event_id=f"file-{observation.content_hash[:16]}",
        capture_kind=resolved_capture_kind,
        adapter=adapter,
        sink=resolved_sink,
        source={
            "provider": source_provider,
            "uri": observation.source_uri,
            "external_id": observation.source_external_id,
            "path": str(observation.path),
            "root": str(observation.root),
            "root_uri": observation.root.as_uri(),
            "relative_path": observation.relative_path,
            "content_hash": observation.content_hash,
            "size_bytes": observation.size_bytes,
            "mtime": observation.mtime,
            **session.source_fields,
            # Bounded, fail-soft instrument-header facts (format_kind, format_*).
            **watch_format_fields(observation.path),
        },
        context={
            # Keep the binding that authorized capture, even if the checkout
            # changes projects before the queued file can be delivered.
            "project_id": resolve_default_project_id(
                config.checkout_root(), None, configured=project_id or config.project_id
            ),
            "question_id": _optional_str(question_id),
            "dataset_ids": _string_list(dataset_ids),
            "tags": _string_list(tags),
            "session_id": session.session_id,
        },
        payload={
            "title": title or observation.path.name,
            "summary": f"Captured {observation.relative_path}.",
            "status": status,
        },
    )


def event_from_manifest(
    config: WatchConfig,
    manifest_path: str | Path,
    *,
    sink: str | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    session_id: str | None = None,
    root: str | Path | None = None,
) -> JsonObject:
    """Build a staged-note event from the manifest at ``manifest_path``.

    With ``root`` (the scanned watch root), the manifest is opened below it
    without following any symlink, so a manifest or folder swapped for a link
    after the scan listed it cannot pull in a JSON file from outside. Without
    ``root`` only the manifest's own name is not followed.
    """

    resolved_root = watch_root_path(root) if root is not None else None
    # Not resolved: the path the scan listed below the root is the one opened.
    path = (
        Path(manifest_path).expanduser().absolute()
        if resolved_root is not None
        else absolute_path_keeping_name(manifest_path)
    )
    raw = _read_manifest_bytes(path, root=resolved_root)
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LTValidationError(f"Watch manifest is not valid JSON: {path}") from exc
    if not isinstance(manifest, dict):
        raise LTValidationError(f"Watch manifest must be a JSON object: {path}")
    content_hash = hashlib.sha256(raw).hexdigest()
    resolved_sink = _sink(sink or _optional_str(manifest.get("sink")) or SINK_STAGED_NOTE)
    if resolved_sink == SINK_ACQUISITION_OUTPUT:
        raise LTValidationError(
            "acquisition-output watches need --mode files: a manifest cannot name "
            f"the file a session output registers: {path}"
        )
    manifest_context = _json_mapping(manifest.get("context") or {})
    source = {
        key: value
        for key, value in _json_mapping(manifest.get("source") or {}).items()
        if key not in FILE_IDENTITY_SOURCE_KEYS
    }
    source.update(
        {
            "provider": _optional_str(source.get("provider")) or "watch-manifest",
            "uri": _optional_str(source.get("uri")) or path.as_uri(),
            "external_id": _optional_str(source.get("external_id"))
            or f"{path.as_uri()}::{content_hash}",
            "manifest_uri": path.as_uri(),
            "manifest_path": str(path),
            "manifest_content_hash": content_hash,
        }
    )
    payload = _json_mapping(manifest.get("payload") or {})
    if manifest.get("title") is not None:
        payload["title"] = str(manifest["title"])
    if manifest.get("summary") is not None:
        payload["summary"] = str(manifest["summary"])
    payload.setdefault("title", f"Watch capture {manifest.get('capture_id') or path.parent.name}")
    payload.setdefault("summary", "Captured watch-folder manifest.")
    if manifest.get("status") is not None:
        payload["manifest_status"] = str(manifest["status"])
    return make_event(
        capture_id=_optional_str(manifest.get("capture_id"))
        or _optional_str(manifest.get("run_id"))
        or path.parent.name,
        event_id=_optional_str(manifest.get("event_id")) or f"manifest-{content_hash[:16]}",
        capture_kind=_optional_str(manifest.get("capture_kind")) or "analysis_evidence",
        adapter=_optional_str(manifest.get("adapter")) or "lt-watch-manifest",
        sink=resolved_sink,
        observed_at=_optional_str(manifest.get("observed_at")),
        source=source,
        context={
            # The scan (flag or watch entry) or the checkout binding picks the
            # project, never the manifest: writing into a watched folder must
            # not choose which project receives the note.
            "project_id": resolve_default_project_id(
                config.checkout_root(), None, configured=project_id or config.project_id
            ),
            "question_id": _optional_str(
                question_id or manifest_context.get("question_id") or manifest.get("question_id")
            ),
            "dataset_ids": _string_list(
                dataset_ids or manifest_context.get("dataset_ids") or manifest.get("dataset_ids")
            ),
            "tags": _string_list(tags or manifest_context.get("tags") or manifest.get("tags")),
            "session_id": _optional_str(
                session_id or manifest_context.get("session_id") or manifest.get("session_id")
            ),
        },
        artifacts=_mapping_list(manifest.get("artifacts")),
        metrics=_json_mapping(manifest.get("metrics") or {}),
        log_excerpt=_optional_str(manifest.get("log_excerpt")) or "",
        payload=payload,
    )


def _read_manifest_bytes(path: Path, *, root: Path | None) -> bytes:
    # One capped read for both the content hash and the parse; a FIFO or
    # device named like a manifest is refused instead of blocking the scan.
    try:
        handle = (
            open_regular_file(path, follow_symlinks=False)
            if root is None
            else open_regular_file_within(root, path)
        )
    except NotRegularFileError as exc:
        raise LTValidationError(
            f"Watch manifest is not a regular file inside the watch root: {path}"
        ) from exc
    with handle:
        size = os.fstat(handle.fileno()).st_size
        raw = b"" if size > MAX_MANIFEST_BYTES else handle.read(MAX_MANIFEST_BYTES + 1)
    if size > MAX_MANIFEST_BYTES or len(raw) > MAX_MANIFEST_BYTES:
        raise LTValidationError(
            f"Watch manifest is {max(size, len(raw))} bytes, over the "
            f"{MAX_MANIFEST_BYTES}-byte limit: {path}"
        )
    return raw


def make_event(
    *,
    capture_id: str,
    capture_kind: str,
    adapter: str,
    sink: str,
    event_id: str | None = None,
    observed_at: str | None = None,
    source: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    artifacts: Sequence[Mapping[str, Any]] | None = None,
    metrics: Mapping[str, Any] | None = None,
    log_excerpt: str = "",
    payload: Mapping[str, Any] | None = None,
) -> JsonObject:
    event = {
        "version": EVENT_VERSION,
        "event_id": event_id or uuid.uuid4().hex,
        "capture_id": _non_empty(capture_id, "capture_id"),
        "capture_kind": _non_empty(capture_kind, "capture_kind"),
        "adapter": _non_empty(adapter, "adapter"),
        "sink": _sink(sink),
        "observed_at": observed_at or utc_now(),
        "source": _json_mapping(source or {}),
        "context": _context_payload(context or {}),
        "artifacts": [_json_mapping(item) for item in artifacts or []],
        "metrics": _json_mapping(metrics or {}),
        "log_excerpt": log_excerpt or "",
        "payload": _json_mapping(payload or {}),
        "host": _json_mapping(capture_host_metadata()),
        "sync": {"status": "pending", "attempts": 0},
    }
    return validate_event(event)


def validate_event(payload: Mapping[str, Any]) -> JsonObject:
    event = dict(payload)
    version = int(event.get("version") or EVENT_VERSION)
    if version != EVENT_VERSION:
        raise LTValidationError(
            f"Unsupported watch event version {version}; expected {EVENT_VERSION}."
        )
    event["version"] = version
    event["event_id"] = _non_empty(str(event.get("event_id") or ""), "event_id")
    event["capture_id"] = _non_empty(str(event.get("capture_id") or ""), "capture_id")
    event["capture_kind"] = _non_empty(str(event.get("capture_kind") or ""), "capture_kind")
    event["adapter"] = _non_empty(str(event.get("adapter") or WATCH_EVIDENCE_ADAPTER), "adapter")
    event["sink"] = _sink(str(event.get("sink") or ""))
    event["observed_at"] = _non_empty(str(event.get("observed_at") or ""), "observed_at")
    event["source"] = _json_mapping(event.get("source") or {})
    event["context"] = _context_payload(event.get("context") or {})
    event["artifacts"] = [
        redact_artifact(_json_mapping(item)) for item in event.get("artifacts") or []
    ]
    event["metrics"] = _json_mapping(event.get("metrics") or {})
    # This also covers old outbox events read for retry.
    event["log_excerpt"] = redact_capture_text(str(event.get("log_excerpt") or ""))
    event["payload"] = _json_mapping(event.get("payload") or {})
    if event["source"].get("manifest_path"):
        context = event["context"]
        context["session_id"] = session_id_from_reference(context.get("session_id"))
        # Folder contents cannot opt the operator into an AI draft. An
        # explicit request on the sync command still applies.
        event["payload"].pop("request_draft", None)
        # A workflow's result is not a review decision. Normalize old queued
        # events here too, including manifests with a nested payload.status.
        workflow_status = event["payload"].get("status")
        if workflow_status and workflow_status != "staged":
            event["payload"].setdefault("manifest_status", str(workflow_status))
        event["payload"]["status"] = "staged"
    event["host"] = _json_mapping(event.get("host") or {})
    sync = event.get("sync") if isinstance(event.get("sync"), Mapping) else {}
    event["sync"] = {
        "status": str(sync.get("status") or "pending"),
        "attempts": int(sync.get("attempts") or 0),
        **{
            str(key): value
            for key, value in sync.items()
            if key not in {"status", "attempts"} and value is not None
        },
    }
    return event


def write_event(event: Mapping[str, Any], outbox: str | Path) -> Path:
    payload = validate_event(event)
    path = event_path(payload, outbox)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return path
    _write_json_atomic(path, payload)
    return path


def _rearm_stale_event(
    path: Path, fresh_event: Mapping[str, Any], *, dry_run: bool = False
) -> bool:
    """Re-arm stale events and refresh the time of an identical pending file."""

    existing = read_event(path)
    sync = existing["sync"]
    fresh = fresh_event["source"]
    prior = existing["source"]
    if sync.get("status") == STALE_SYNC_STATE:
        refreshed = validate_event(fresh_event)
        refreshed["sync"] = {
            "status": "pending",
            "attempts": int(sync.get("attempts") or 0),
            "rearmed_at": utc_now(),
        }
    elif (
        sync.get("status") in {"pending", "failed"}
        and not sync.get("note_id")
        and not sync.get("output_id")
        and "mtime" in fresh
        and fresh["mtime"] != prior.get("mtime")
        and all(fresh.get(k) == prior.get(k) for k in ("path", "content_hash", "size_bytes"))
    ):
        # Preserve the original context and delivery history. The scan
        # re-verified these same bytes at a newer filesystem timestamp.
        refreshed = {**existing, "source": {**prior, "mtime": fresh["mtime"]}}
    else:
        return False
    if dry_run:
        return True
    with _outbox.outbox_lock(path.parent) as acquired:
        if not acquired or read_event(path) != existing:
            return False
        _write_json_atomic(path, refreshed)
    return True


def read_event(path: str | Path) -> JsonObject:
    resolved = Path(path).expanduser()
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LTValidationError(f"Watch event is not valid JSON: {resolved}") from exc
    if not isinstance(payload, dict):
        raise LTValidationError(f"Watch event must be a JSON object: {resolved}")
    return validate_event(payload)


def _event_identity(event: Mapping[str, Any]) -> tuple[object, ...]:
    context = event.get("context") or {}
    destination = "session_id" if event["sink"] == SINK_ACQUISITION_OUTPUT else "project_id"
    key = (
        event["capture_id"],
        event["sink"],
        event["event_id"],
        context.get(destination) if isinstance(context, Mapping) else None,
    )
    # Restoring prior figure bytes is a fresh save. Keep one queue entry per
    # observation while retries of the same save still address the same note.
    if (event.get("payload") or {}).get("client_capture_id"):
        return (*key, event["observed_at"])
    return key


def event_path(event: Mapping[str, Any], outbox: str | Path) -> Path:
    payload = validate_event(event)
    capture_id = _safe_filename_part(payload["capture_id"])
    sink = _safe_path_part(payload["sink"])
    event_id = _safe_path_part(payload["event_id"])
    legacy = Path(outbox).expanduser().resolve() / f"{capture_id}.{sink}.{event_id}.json"
    # These captures can be queued for multiple projects.
    source = payload["source"]
    if not (
        source.get("path")
        or source.get("manifest_path")
        or payload["capture_kind"] in {"notebook", "pipeline_run", "agent_session_retrospective"}
    ):
        return legacy
    previous = _outbox.scoped_event_path(legacy, payload, _event_identity)
    if not (source.get("manifest_path") and source.get("external_id")):
        return previous

    # The old filename can represent a different folder with the same name
    # and identical manifest bytes. Keep a prior delivery for the same source.
    if previous.is_file() and read_event(previous)["source"].get("external_id") == source.get(
        "external_id"
    ):
        return previous
    return _outbox.scoped_event_path(
        legacy, payload, lambda item: (*_event_identity(item), item["source"]["external_id"])
    )


def list_event_files(outbox: str | Path) -> list[Path]:
    return _outbox.list_event_files(outbox)


PIPELINE_CREDENTIAL_WARNING = (
    "A prior pipeline report may contain a credential. Move it out of the queue "
    "for private review, then report the run again."
)


def pipeline_needs_review(event: JsonObject) -> bool:
    """Older pipeline clients saved raw IDs, tags and reviewer fields."""
    if event["capture_kind"] != "pipeline_run":
        return False
    metadata = event["payload"].get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    if any(looks_secret_name(key) and value != REDACTED for key, value in metadata.items()):
        return True
    # A watch event renders cached Markdown. Its raw text can still hold a
    # log filename or pointer title that was scrubbed on the structured copy.
    # The generated heading joins the run ID and status with a colon. A
    # harmless ID such as "z-token" would look like a credential assignment.
    # Check the ID and label separately in the original metadata.
    body = str(event["payload"].get("body") or "")
    fields = [
        *metadata.values(),
        *event["context"]["tags"],
        event["payload"].get("summary"),
        body.removeprefix(f"# {event['payload'].get('title')}\n"),
    ]
    for value in fields:
        if not isinstance(value, str):
            continue
        # End a masked query before its generated ID suffix or Markdown
        # punctuation. Otherwise a second pass can mistake those for a secret.
        # Do not add trailing spaces to an already masked header. They
        # would be stripped on the second pass and trigger a false hold.
        value = re.sub(rf"{re.escape(REDACTED)}(?=\S)", REDACTED + " ", value)
        if redact_capture_text(value) != value:
            return True
    return False


def outbox_status(outbox: str | Path) -> JsonObject:
    events: list[JsonObject] = []
    counts: dict[str, int] = {}
    unreadable = 0
    for path in list_event_files(outbox):
        try:
            event = read_event(path)
        except Exception as exc:  # noqa: BLE001 - surface, don't abort status.
            unreadable += 1
            events.append(
                {"path": str(path), "sync_status": "unreadable", "last_error": str(exc)}
            )
            continue
        status = str(event.get("sync", {}).get("status") or "pending")
        held = pipeline_needs_review(event)
        counts[status] = counts.get(status, 0) + 1
        events.append(
            {
                "path": str(path.parent if held else path),
                "event_id": event["event_id"],
                "capture_id": REDACTED if held else event["capture_id"],
                "capture_kind": event["capture_kind"],
                "sink": event["sink"],
                "project_id": event["context"].get("project_id"),
                "session_id": event["context"].get("session_id"),
                "sync_status": status,
                "note_id": event.get("sync", {}).get("note_id"),
                "output_id": event.get("sync", {}).get("output_id"),
                "change_set_id": event.get("sync", {}).get("change_set_id"),
                "last_error": (
                    PIPELINE_CREDENTIAL_WARNING
                    if held and not event["sync"].get("note_id")
                    else event["sync"].get("last_error")
                ),
            }
        )
    return {
        "outbox": str(Path(outbox).expanduser()),
        "total": len(events),
        # Always present, so an all-adapter status can sum them uniformly.
        "pending": counts.get("pending", 0),
        "failed": counts.get("failed", 0),
        "synced": counts.get("synced", 0),
        "quarantined": _outbox.count_quarantined(outbox),
        "unreadable": unreadable,
        "skipped_commits": _outbox.count_skipped_commits(outbox),
        "events": events,
        **counts,
    }


def scan_watch(
    config: WatchConfig,
    *,
    mode: str,
    root: str | Path,
    sink: str = SINK_STAGED_NOTE,
    pattern: str = DEFAULT_MANIFEST_PATTERN,
    include_patterns: Sequence[str] | None = None,
    exclude_patterns: Sequence[str] | None = None,
    limit: int | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    session_id: str | None = None,
    source_provider: str | None = None,
    adapter: str | None = None,
    dry_run: bool = False,
) -> JsonObject:
    resolved_mode = _mode(mode)
    resolved_root = watch_root_path(root)
    if not resolved_root.exists():
        raise LTValidationError(f"watch root is not an existing path: {resolved_root}")
    matched: list[Path]
    if resolved_mode == MODE_MANIFEST:
        if not resolved_root.is_dir():
            raise LTValidationError(f"manifest watch root must be a directory: {resolved_root}")
        # Symlinked manifests are skipped, as discover_files skips symlinked
        # files: a link could pull a JSON file from outside the root.
        matched = sorted(
            path
            for path in resolved_root.rglob(pattern)
            if not path.is_symlink() and path.is_file()
        )
    else:
        matched = discover_files(
            resolved_root,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
        )
    matched_count = len(matched)
    imported: list[JsonObject] = []
    errors: list[JsonObject] = []
    for path in matched:
        if limit is not None and len(imported) >= limit:
            break
        try:
            if resolved_mode == MODE_MANIFEST:
                event = event_from_manifest(
                    config,
                    path,
                    sink=sink,
                    project_id=project_id,
                    question_id=question_id,
                    dataset_ids=dataset_ids,
                    tags=tags,
                    session_id=session_id,
                    root=resolved_root,
                )
            else:
                event = event_from_file(
                    config,
                    path,
                    root=resolved_root,
                    sink=sink,
                    project_id=project_id,
                    question_id=question_id,
                    dataset_ids=dataset_ids,
                    tags=tags,
                    session_id=session_id,
                    source_provider=source_provider or "local-folder",
                    adapter=adapter
                    or (
                        "lt-watch-acquisition"
                        if sink == SINK_ACQUISITION_OUTPUT
                        else "lt-watch-files"
                    ),
                )
            target_path = event_path(event, config.outbox_path())
            already_present = target_path.exists()
            rearmed = False
            if already_present:
                stale = _rearm_stale_event(target_path, event, dry_run=dry_run)
                # Only new or restored captures spend the scan budget.
                if limit is not None and not stale:
                    continue
                rearmed = stale and not dry_run
            elif not dry_run:
                target_path = write_event(event, config.outbox_path())
            imported.append(
                {
                    "source": str(path),
                    "event_path": str(target_path),
                    "event_id": event["event_id"],
                    "capture_id": event["capture_id"],
                    "sink": event["sink"],
                    "already_present": already_present,
                    "rearmed": rearmed,
                }
            )
        except Exception as exc:  # noqa: BLE001 - report every bad source in the batch.
            errors.append({"source": str(path), "error": str(exc)})
    return {
        "command": "watch-scan",
        "mode": resolved_mode,
        "root": str(resolved_root),
        "sink": sink,
        "dry_run": dry_run,
        "matched": matched_count,
        "processed": len(imported) + len(errors),
        "imported": imported,
        "errors": errors,
    }


def scan_entry(
    config: WatchConfig,
    watch: Mapping[str, Any],
    *,
    root: str | Path,
    dry_run: bool,
    limit: int | None,
) -> JsonObject:
    """Apply the same scan options to one-off and saved roots."""
    return scan_watch(
        config,
        mode=str(watch.get("mode") or MODE_FILES),
        root=root,
        sink=str(watch.get("sink") or SINK_STAGED_NOTE),
        pattern=str(watch.get("pattern") or DEFAULT_MANIFEST_PATTERN),
        include_patterns=_string_list(watch.get("include")) or None,
        exclude_patterns=_string_list(watch.get("exclude")) or None,
        limit=limit,
        project_id=_optional_str(watch.get("project_id")),
        question_id=_optional_str(watch.get("question_id")),
        dataset_ids=_string_list(watch.get("dataset_ids")),
        tags=_string_list(watch.get("tags")),
        session_id=_optional_str(watch.get("session_id")),
        source_provider=_optional_str(watch.get("source_provider")),
        adapter=_optional_str(watch.get("adapter")),
        dry_run=dry_run,
    )


def scan_configured(
    config: WatchConfig,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> JsonObject:
    summaries = []
    errors: list[JsonObject] = []
    for saved in config.watches:
        watch = {**saved, **(overrides or {})}
        if overrides and overrides.get("exclude"):
            watch["exclude"] = [*_string_list(saved.get("exclude")), *overrides["exclude"]]
        try:
            summary = scan_entry(
                config,
                watch,
                root=config.watch_root(str(watch["root"])),
                dry_run=dry_run,
                limit=limit,
            )
            summary["name"] = watch.get("name")
            summaries.append(summary)
            label = watch.get("name") or watch["root"]
            errors.extend({"watch": label, **error} for error in summary["errors"])
            if limit is not None:
                limit -= len(summary["imported"])
        except Exception as exc:  # noqa: BLE001 - keep processing configured watches.
            errors.append({"watch": watch.get("name") or watch.get("root"), "error": str(exc)})
    return {
        "command": "watch-scan",
        "configured": True,
        "dry_run": dry_run,
        "watches": summaries,
        "errors": errors,
    }


def sync_outbox(
    client: LabTracker,
    config: WatchConfig,
    *,
    dry_run: bool = False,
    request_draft: bool = False,
    limit: int | None = None,
) -> JsonObject:
    return sync_outbox_path(
        client,
        config.outbox_path(),
        dry_run=dry_run,
        request_draft=request_draft,
        limit=limit,
        default_project_id=resolve_default_project_id(
            config.checkout_root(), client, configured=config.project_id
        ),
    )


def sync_outbox_path(
    client: LabTracker,
    outbox: Path,
    *,
    dry_run: bool = False,
    request_draft: bool = False,
    limit: int | None = None,
    default_project_id: str | None = None,
) -> JsonObject:
    """Drain the watch outbox at ``outbox`` (no config needed; see ``lt outbox``).

    ``default_project_id`` fills events queued before a project was bound;
    without one it is resolved from the checkout the outbox lives in.
    """

    outbox = Path(outbox).expanduser()
    note_indexes: dict[str, EvidenceNoteIndex] = {}
    if default_project_id is None:
        default_project_id = resolve_default_project_id(checkout_root_for_outbox(outbox), client)

    def _is_actionable(event: JsonObject) -> bool:
        if pipeline_needs_review(event):
            return False
        sync = event.get("sync", {})
        if event_not_due(event) and not sync.get("note_id"):
            return False
        already_synced = str(sync.get("status") or "") in TERMINAL_SYNC_STATES
        needs_draft = (
            (request_draft or _event_requests_draft(event))
            and event["sink"] == SINK_STAGED_NOTE
            and sync.get("note_id")
            and not sync.get("change_set_id")
        )
        return (not already_synced) or bool(needs_draft)

    def _process(path: Path, event: JsonObject) -> JsonObject:
        return _sync_event(
            client,
            path=path,
            event=event,
            note_indexes=note_indexes,
            dry_run=dry_run,
            request_draft=request_draft,
            default_project_id=default_project_id,
        ).to_dict()

    def _skipped(path: Path, event: JsonObject) -> JsonObject:
        sync = event.get("sync", {})
        if pipeline_needs_review(event):
            # The old filename itself may contain a credential.
            return WatchSyncResult(
                action="skipped",
                path=str(path.parent),
                event_id=event["event_id"],
                capture_id=REDACTED,
                sink=event["sink"],
                note_id=sync.get("note_id"),
                error="" if sync.get("note_id") else PIPELINE_CREDENTIAL_WARNING,
            ).to_dict()
        return WatchSyncResult(
            action="skipped",
            path=str(path),
            event_id=event["event_id"],
            capture_id=event["capture_id"],
            sink=event["sink"],
            note_id=_optional_str(sync.get("note_id")),
            output_id=_optional_str(sync.get("output_id")),
            change_set_id=_optional_str(sync.get("change_set_id")),
            reason=(
                STALE_SYNC_STATE
                if str(sync.get("status") or "") == STALE_SYNC_STATE
                else NOT_DUE_REASON
                if event_not_due(event) and not sync.get("note_id")
                else "already_synced"
            ),
        ).to_dict()

    def _failed(path: Path, event: JsonObject, exc: Exception) -> JsonObject:
        message = redact_capture_text(str(exc)) or type(exc).__name__
        event = _record_sync_failure(path, event, message, dry_run=dry_run)
        return WatchSyncResult(
            action="failed",
            path=str(path),
            event_id=event["event_id"],
            capture_id=event["capture_id"],
            sink=event["sink"],
            error=message,
        ).to_dict()

    return _outbox.drain_outbox(
        outbox=outbox,
        command="watch-sync",
        dry_run=dry_run,
        request_draft=request_draft,
        limit=limit,
        read_event=read_event,
        is_actionable=_is_actionable,
        process=_process,
        on_skipped=_skipped,
        on_failure=_failed,
    )


def event_not_due(event: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Whether the event's reserved ``payload.deliver_after`` time is still ahead."""

    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    value = str(payload.get(DELIVER_AFTER_KEY) or "").strip()
    if not value:
        return False
    try:
        due = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) < due


def render_event_note(event: Mapping[str, Any]) -> str:
    payload = validate_event(event)
    context = payload["context"]
    source = payload["source"]
    title = str(payload["payload"].get("title") or f"Watch capture {payload['capture_id']}")
    summary = str(payload["payload"].get("summary") or "Captured watch-folder evidence.")
    lines = [
        f"# {title}",
        "",
        summary,
        "",
        "## Capture",
        f"- Capture ID: `{payload['capture_id']}`",
        f"- Event ID: `{payload['event_id']}`",
        f"- Capture kind: `{payload['capture_kind']}`",
        f"- Sink: `{payload['sink']}`",
        f"- Adapter: `{payload['adapter']}`",
        f"- Observed at: {payload['observed_at']}",
    ]
    if source.get("uri"):
        lines.append(f"- Source URI: {source['uri']}")
    if source.get("external_id"):
        lines.append(f"- Source external ID: `{source['external_id']}`")
    if source.get("relative_path"):
        lines.append(f"- Relative path: `{source['relative_path']}`")
    if source.get("content_hash"):
        lines.append(f"- Content hash: `{source['content_hash']}`")
    if source.get("size_bytes") is not None:
        lines.append(f"- Size bytes: {source['size_bytes']}")
    if context.get("project_id"):
        lines.extend(["", "## Research Context", f"- Project: `{context['project_id']}`"])
        if context.get("question_id"):
            lines.append(f"- Candidate question: `{context['question_id']}`")
        if context["dataset_ids"]:
            lines.append(
                "- Candidate datasets: "
                + ", ".join(f"`{item}`" for item in context["dataset_ids"])
            )
        if context["tags"]:
            lines.append(f"- Tags: {', '.join(context['tags'])}")
    if context.get("session_id"):
        if not context.get("project_id"):
            lines.extend(["", "## Research Context"])
        lines.append(f"- Session: `{context['session_id']}`")
    if payload["artifacts"]:
        lines.extend(["", "## Artifact Pointers"])
        for artifact in payload["artifacts"]:
            label = artifact.get("title") or artifact.get("uri") or "artifact"
            lines.append(f"- {label}")
            for key in ("kind", "uri", "summary", "content_hash", "size_bytes"):
                if artifact.get(key) is not None:
                    lines.append(f"  - {key}: {artifact[key]}")
    if payload["metrics"]:
        lines.extend(["", "## Metrics"])
        for key, value in sorted(payload["metrics"].items()):
            lines.append(f"- {key}: {value}")
    if payload["log_excerpt"]:
        lines.extend(["", "## Log Excerpt", "```text", payload["log_excerpt"].strip(), "```"])
    return "\n".join(lines).strip() + "\n"


def is_hidden_relative(path: Path, *, relative_to: Path) -> bool:
    return _is_hidden_relative(path, relative_to=relative_to)


def matches_any(path: Path, *, root: Path, patterns: Sequence[str]) -> bool:
    return _matches_any(path, root=root, patterns=patterns)


def local_folder_external_id(root: Path, relative_path: str) -> str:
    return _local_folder_external_id(root, relative_path)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def checkout_root_for_outbox(outbox: Path) -> Path | None:
    """The checkout an outbox belongs to: the parent of its ``.lab-tracker`` dir.

    ``None`` for an outbox placed outside any ``.lab-tracker`` directory (an
    absolute ``LAB_TRACKER_WATCH_OUTBOX``), where no ``lt_ids.json`` applies.
    """

    for parent in outbox.resolve().parents:
        if parent.name == CONFIG_DIR_NAME:
            return parent.parent
    return None


def resolve_default_project_id(
    checkout_root: Path | None,
    client: LabTracker | None,
    *,
    configured: str | None = None,
) -> str | None:
    """Project for events that were queued before a project was bound.

    The watch config first, then the checkout's ``lt_ids.json``, then the
    environment, then the client's own default. An event that names its
    project keeps it.
    """

    if configured:
        return configured
    if checkout_root is not None:
        with suppress(OSError, ValueError):
            payload = json.loads((checkout_root / LT_IDS_FILENAME).read_text(encoding="utf-8"))
            if isinstance(payload, Mapping) and str(payload.get("project_id") or "").strip():
                return str(payload["project_id"]).strip()
    env_value = os.getenv("LAB_TRACKER_PROJECT_ID")
    if env_value:
        return env_value
    default = getattr(client, "default_project_id", None)
    return str(default) if default else None


def _sync_event(
    client: LabTracker,
    *,
    path: Path,
    event: JsonObject,
    note_indexes: dict[str, EvidenceNoteIndex],
    dry_run: bool,
    request_draft: bool,
    default_project_id: str | None = None,
) -> WatchSyncResult:
    sync = event.get("sync", {})
    already_delivered = bool(sync.get("note_id") or sync.get("output_id"))
    # Staleness only guards the upload itself; an event already delivered and
    # revisited for a draft retry must keep its synced state.
    check = _SourceCheck() if already_delivered else _check_source(event)
    if check.stale_reason:
        if not dry_run:
            _record_sync_failure(
                path, event, check.stale_reason, dry_run=False, status=STALE_SYNC_STATE
            )
        return WatchSyncResult(
            action="stale",
            path=str(path),
            event_id=event["event_id"],
            capture_id=event["capture_id"],
            sink=event["sink"],
            error=check.stale_reason,
        )
    if event["sink"] == SINK_STAGED_NOTE:
        return _sync_staged_note(
            client,
            path=path,
            event=event,
            note_indexes=note_indexes,
            dry_run=dry_run,
            request_draft=request_draft,
            default_project_id=default_project_id,
            source_payload=check.payload,
        )
    if event["sink"] == SINK_ACQUISITION_OUTPUT:
        return _sync_acquisition_output(client, path=path, event=event, dry_run=dry_run)
    raise LTValidationError(f"Unsupported watch sink: {event['sink']}")


def _receipt_id(record: LTRecord | None, key: str, project_id: str | None = None) -> str:
    # A different ID on the same receipt cannot stand in for the saved record.
    value = record.get(key) if record is not None else None
    if record is None or not isinstance(value, str) or not value.strip():
        raise LTAPIError(f"Delivery could not be confirmed. The reply lacked {key}.")
    if project_id and str(record.get("project_id", project_id)).lower() != project_id.lower():
        raise LTAPIError("Delivery could not be confirmed. The reply belongs to another project.")
    return value


def _note_receipt_id(
    note: LTRecord | None, project_id: str, expected: Mapping[str, NoteMetadataScalar]
) -> str:
    note_id = _receipt_id(note, "note_id", project_id)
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


def _sync_staged_note(
    client: LabTracker,
    *,
    path: Path,
    event: JsonObject,
    note_indexes: dict[str, EvidenceNoteIndex],
    dry_run: bool,
    request_draft: bool,
    default_project_id: str | None = None,
    source_payload: bytes | None = None,
) -> WatchSyncResult:
    source_path = _source_file_path(event["source"])
    note_id = _optional_str(event.get("sync", {}).get("note_id"))
    note: LTRecord | None = None
    change_set_id = _optional_str(event.get("sync", {}).get("change_set_id"))
    project_id = _optional_str(event["context"].get("project_id")) or default_project_id
    if not project_id:
        raise LTValidationError(
            "project_id must not be empty: bind the project with 'lt project bind' "
            "or 'lt watch add --project' and sync again."
        )
    targets = _declared_targets(event, project_id=project_id)
    if not note_id and source_path:
        if source_payload is None:
            # The upload sends only bytes _check_source read and verified;
            # re-reading the path here would reopen the check/read race.
            raise LTValidationError(f"watched file was not verified before upload: {source_path}")
        if (
            not dry_run
            and event["adapter"]
            in {
                f"lab-tracker-client-{event['capture_kind']}",
                "lab-tracker-matlab-figure",
            }
            and event["payload"].get("client_capture_id")
        ):
            from lab_tracker_client.figure import sync_queued_capture

            capture = sync_queued_capture(
                client,
                project_id=project_id,
                event=event,
                source_payload=source_payload,
                metadata=_event_metadata(event, project_id=project_id),
                targets=targets,
            )
            # A figure revision may legitimately use a different evidence key.
            note_id = _receipt_id(capture.note, "note_id", project_id)
            action = "skipped" if capture.action == "coalesced" else capture.action
            reason = "duplicate" if capture.action == "coalesced" else capture.reason
        else:
            result = client.import_evidence_file(
                project_id=project_id,
                file_path=source_path,
                payload=source_payload,
                source_provider=str(event["source"].get("provider") or "local-folder"),
                source_external_id=_event_source_external_id(event),
                source_uri=str(event["source"].get("uri") or Path(source_path).as_uri()),
                adapter=str(event["adapter"]),
                title=str(event["payload"].get("title") or Path(source_path).name),
                metadata=_event_metadata(event, project_id=project_id),
                status=str(event["payload"].get("status") or "staged"),
                dry_run=dry_run,
                evidence_note_index=outbox_note_index(
                    client,
                    note_indexes,
                    project_id=project_id,
                    outbox=path.parent,
                    dry_run=dry_run,
                ),
                targets=targets,
                observed_at=str(event["observed_at"]),
                client_capture_id=_optional_str(event["payload"].get("client_capture_id")),
            )
            if dry_run:
                return WatchSyncResult(
                    action="skipped",
                    path=str(path),
                    event_id=event["event_id"],
                    capture_id=event["capture_id"],
                    sink=event["sink"],
                    reason="dry_run",
                )
            note_id = _note_receipt_id(result.note, project_id, result.metadata)
            action = result.action
            reason = result.reason
    elif not note_id:
        # Content-bearing events (e.g. git snapshots) carry their evidence
        # text in the reserved payload.body key; other events render.
        body = event["payload"].get("body")
        evidence = body if isinstance(body, str) and body.strip() else render_event_note(event)
        evidence_bytes = evidence.encode("utf-8")
        content_hash = hashlib.sha256(evidence_bytes).hexdigest()
        metadata = build_evidence_metadata(
            source_provider=str(event["source"].get("provider") or "watch-manifest"),
            source_uri=str(event["source"].get("uri") or path.as_uri()),
            source_external_id=_event_source_external_id(event),
            content_hash=content_hash,
            capture_kind=str(event["capture_kind"]),
            adapter=str(event["adapter"]),
            title=str(event["payload"].get("title") or f"Watch capture {event['capture_id']}"),
            observed_at=str(event["observed_at"]),
            metadata=_event_metadata(event, project_id=project_id),
        )
        evidence_key = (
            str(metadata["evidence_source_provider"]),
            str(metadata["evidence_source_external_id"]),
            str(metadata["evidence_content_hash"]),
        )
        index = outbox_note_index(
            client,
            note_indexes,
            project_id=project_id,
            outbox=path.parent,
            dry_run=dry_run,
        )
        note = index.get(evidence_key)
        if dry_run:
            return WatchSyncResult(
                action="skipped",
                path=str(path),
                event_id=event["event_id"],
                capture_id=event["capture_id"],
                sink=event["sink"],
                reason="dry_run",
            )
        if note is None:
            capture_key = f"{_event_source_external_id(event)}:{event['event_id']}"
            if event["source"].get("notebook_path"):
                # Daily pages can share the same relative label in different
                # folders. The notebook's capture ID includes its path digest.
                capture_key += f":{event['capture_id']}"
            note = client._upload_note_file_payload(
                project_id=project_id,
                path=path.with_suffix(".md"),
                payload=evidence_bytes,
                metadata=metadata,
                status=str(event["payload"].get("status") or "staged"),
                content_type="text/markdown",
                client_capture_id=_client_capture_id(capture_key),
                targets=targets,
            )
            action = "imported"
            reason = ""
        else:
            action = "skipped"
            reason = "duplicate"
        note_id = _note_receipt_id(note, project_id, metadata)
        if action == "imported":
            index[evidence_key] = note
    else:
        action = "synced"
        reason = ""
    draft_error = ""
    if (
        (request_draft or _event_requests_draft(event))
        and note_id
        and not change_set_id
        and not dry_run
    ):
        try:
            draft = client.create_analysis_graph_draft(note_id)
            if draft.get("source_note_id", note_id) != note_id:
                raise LTAPIError("The draft reply belongs to a different note.")
            change_set_id = _receipt_id(draft, "change_set_id", project_id)
        except Exception as exc:  # noqa: BLE001 - evidence sync succeeded; draft can retry later.
            draft_error = redact_capture_text(str(exc)) or type(exc).__name__
    if not dry_run and note_id:
        _record_sync_success(
            path,
            event,
            note_id=note_id,
            output_id=None,
            change_set_id=change_set_id,
            draft_error=draft_error,
        )
    return WatchSyncResult(
        action=action,
        path=str(path),
        event_id=event["event_id"],
        capture_id=event["capture_id"],
        sink=event["sink"],
        note_id=note_id,
        change_set_id=change_set_id,
        reason=reason,
        error=draft_error,
    )


def _sync_acquisition_output(
    client: LabTracker,
    *,
    path: Path,
    event: JsonObject,
    dry_run: bool,
) -> WatchSyncResult:
    session_id = _non_empty(_optional_str(event["context"].get("session_id")) or "", "session_id")
    source = event["source"]
    file_path = _non_empty(
        _optional_str(source.get("relative_path")) or _optional_str(source.get("path")) or "",
        "file_path",
    )
    checksum = _non_empty(_optional_str(source.get("content_hash")) or "", "content_hash")
    size_bytes = source.get("size_bytes")
    if dry_run:
        return WatchSyncResult(
            action="skipped",
            path=str(path),
            event_id=event["event_id"],
            capture_id=event["capture_id"],
            sink=event["sink"],
            reason="dry_run",
        )
    output = client.register_acquisition_output(
        session_id,
        file_path=file_path,
        checksum=checksum,
        size_bytes=int(size_bytes) if size_bytes is not None else None,
    )
    output_id = _receipt_id(output, "output_id")
    if (
        str(output.get("session_id", session_id)).lower() != session_id.lower()
        or output.get("file_path", file_path) != file_path
        or output.get("checksum", checksum) != checksum
        or (size_bytes is not None and output.get("size_bytes", size_bytes) != int(size_bytes))
    ):
        raise LTAPIError("Delivery could not be confirmed. The reply names another session output.")
    _record_sync_success(
        path,
        event,
        note_id=None,
        output_id=output_id,
        change_set_id=None,
        draft_error="",
    )
    return WatchSyncResult(
        action="registered",
        path=str(path),
        event_id=event["event_id"],
        capture_id=event["capture_id"],
        sink=event["sink"],
        output_id=output_id,
    )


def _record_sync_success(
    path: Path,
    event: JsonObject,
    *,
    note_id: str | None,
    output_id: str | None,
    change_set_id: str | None,
    draft_error: str,
) -> None:
    sync = dict(event.get("sync") or {})
    sync.update(
        {
            "status": "synced",
            "synced_at": utc_now(),
            "last_error": draft_error or None,
        }
    )
    if note_id:
        sync["note_id"] = note_id
    if output_id:
        sync["output_id"] = output_id
    if change_set_id:
        sync["change_set_id"] = change_set_id
    if draft_error:
        sync["last_draft_error"] = draft_error
    else:
        sync.pop("last_draft_error", None)
    event["sync"] = {key: value for key, value in sync.items() if value is not None}
    _write_json_atomic(path, event)


def _record_sync_failure(
    path: Path,
    event: JsonObject,
    error: str,
    *,
    dry_run: bool,
    status: str = "failed",
) -> JsonObject:
    sync = dict(event.get("sync") or {})
    sync.update(
        {
            "status": status,
            "attempts": int(sync.get("attempts") or 0) + 1,
            "last_error": error,
            "last_attempt_at": utc_now(),
        }
    )
    event["sync"] = sync
    if not dry_run:
        _write_json_atomic(path, event)
    return event


@dataclass(frozen=True)
class _SourceCheck:
    """An event's source re-checked against its scan before sync."""

    stale_reason: str = ""
    # A staged note's source file bytes: read once, verified against the scan,
    # and uploaded as they are, so what is sent is exactly what was checked.
    payload: bytes | None = None


def _stale_reason(event: Mapping[str, Any]) -> str:
    return _check_source(event).stale_reason


def _check_source(event: Mapping[str, Any]) -> _SourceCheck:
    source = _json_mapping(event.get("source") or {})
    if source.get("manifest_path") and event.get("sink") == SINK_ACQUISITION_OUTPUT:
        # Queued by an older client, which let the manifest name the output's
        # path and checksum. Scans now refuse that pairing; so does sync.
        return _SourceCheck(
            "a watch manifest cannot register a session output; rescan the folder "
            f"with --mode files --sink acquisition-output: {source['manifest_path']}"
        )
    path = _source_file_path(source)
    payload: bytes | None = None
    if path:
        fingerprint: FileFingerprint | None
        if event.get("sink") == SINK_STAGED_NOTE:
            snapshot = _read_source_snapshot(path)
            if isinstance(snapshot, str):
                return _SourceCheck(snapshot)
            payload, fingerprint = snapshot
        else:
            fingerprint = stable_file_fingerprint(path)
        if fingerprint is None:
            return _SourceCheck(_UNREADABLE_SOURCE_REASON.format(path=path))
        if (
            fingerprint.checksum != source.get("content_hash")
            or fingerprint.size_bytes != source.get("size_bytes")
            # An adapter that cannot reproduce Python's float st_mtime bit for
            # bit (the MATLAB offline queue) records none; hash and size still
            # decide.
            or ("mtime" in source and fingerprint.mtime != source.get("mtime"))
        ):
            return _SourceCheck(f"watched file changed since scan: {path}")
    manifest_path = _optional_str(source.get("manifest_path"))
    if manifest_path and source.get("manifest_content_hash"):
        manifest = Path(manifest_path)
        try:
            # Its own name is not followed (the scan never reads a symlinked
            # manifest), and one over the scan's size cap has changed anyway.
            with open_regular_file(manifest, follow_symlinks=False) as handle:
                too_large = os.fstat(handle.fileno()).st_size > MAX_MANIFEST_BYTES
                manifest_hash = (
                    ""
                    if too_large
                    else hashlib.sha256(handle.read(MAX_MANIFEST_BYTES + 1)).hexdigest()
                )
        except FileNotFoundError:
            return _SourceCheck(f"watch manifest is missing: {manifest}")
        except NotRegularFileError:
            return _SourceCheck(f"watch manifest is not a regular file: {manifest}")
        if manifest_hash != source.get("manifest_content_hash"):
            return _SourceCheck(f"watch manifest changed since scan: {manifest}")
    return _SourceCheck(payload=payload)


def _source_file_path(source: Mapping[str, Any]) -> str | None:
    """The local file a sync re-checks (and a staged note uploads), if any.

    A manifest event has none: event_from_manifest drops file identity keys,
    and one queued by an older client keeps any ``path`` it carries ignored.
    """

    if source.get("manifest_path"):
        return None
    return _optional_str(source.get("path"))


_UNREADABLE_SOURCE_REASON = "watched file is missing, not a regular file, or still changing: {path}"


def _read_source_snapshot(path: str) -> tuple[bytes, FileFingerprint] | str:
    """Read a staged note's source file once, for the stale check and the upload.

    Scans record resolved paths, so a symlink at ``path`` now was swapped in
    since: the final component is opened without following it, and only a
    regular file is read (a device or FIFO is refused without blocking). A
    file with other hard links is refused too: a hard link inside the watched
    folder can name any file its creator could link, such as a private key.
    Returns the stale reason when the file is missing, refused, or changed
    while read.
    """

    unreadable = _UNREADABLE_SOURCE_REASON.format(path=path)
    try:
        with open_regular_file(Path(path).expanduser(), follow_symlinks=False) as handle:
            before = os.fstat(handle.fileno())
            if before.st_nlink > 1:
                return (
                    "watched file has other hard links, so its bytes may belong to a "
                    f"file outside the watch root; copy it in instead: {path}"
                )
            if before.st_size > MAX_UPLOAD_BYTES:
                raise LTValidationError(
                    f"Upload file is {before.st_size} bytes, over the "
                    f"{MAX_UPLOAD_BYTES}-byte limit: {path}"
                )
            payload = handle.read(MAX_UPLOAD_BYTES + 1)
            after = os.fstat(handle.fileno())
    except (FileNotFoundError, PermissionError, NotRegularFileError):
        return unreadable
    if len(payload) != after.st_size or (before.st_size, before.st_mtime) != (
        after.st_size,
        after.st_mtime,
    ):
        return unreadable
    return payload, FileFingerprint(
        size_bytes=after.st_size,
        mtime=after.st_mtime,
        checksum=hashlib.sha256(payload).hexdigest(),
    )


def _event_metadata(
    event: Mapping[str, Any], *, project_id: str | None
) -> dict[str, NoteMetadataScalar]:
    payload = validate_event(event)
    context = payload["context"]
    source = payload["source"]
    metadata: dict[str, NoteMetadataScalar] = {
        "watch_event_id": payload["event_id"],
        "watch_capture_id": payload["capture_id"],
        "watch_capture_kind": payload["capture_kind"],
        "watch_sink": payload["sink"],
        "watch_adapter": payload["adapter"],
        "watch_artifact_count": len(payload["artifacts"]),
    }
    for key in ("project_id", "question_id", "session_id"):
        if context.get(key):
            metadata[f"watch_{key}"] = str(context[key])
    if source.get("session_source"):
        metadata["watch_session_source"] = str(source["session_source"])
    if source.get("manifest_path") and payload["payload"].get("manifest_status"):
        metadata["watch_manifest_status"] = str(payload["payload"]["manifest_status"])[:500]
    # Adapters that queue through this outbox (figure capture offline) carry
    # their own scalar metadata under the reserved payload.metadata key.
    extra = payload["payload"].get("metadata")
    if isinstance(extra, Mapping):
        for key, value in extra.items():
            if isinstance(value, (str, bool, int, float)) and not str(key).startswith(
                ("evidence_", "watch_")
            ):
                metadata[str(key)] = value
    if context["dataset_ids"]:
        metadata["watch_dataset_ids"] = ",".join(context["dataset_ids"])
    if _declared_targets(payload, project_id=project_id):
        metadata[DECLARED_TARGET_SOURCE_KEY] = _declared_target_source(context, source)
    if context["tags"]:
        metadata["watch_tags"] = ",".join(context["tags"])
    for key in ("relative_path", "content_hash", "size_bytes", "manifest_content_hash"):
        if source.get(key) is not None:
            metadata[f"watch_{key}"] = source[key]
    for key, value in source.items():
        if str(key).startswith(("git_", "format_")) and isinstance(
            value, (str, bool, int, float)
        ):
            metadata[str(key)] = value
    host = payload.get("host") if isinstance(payload.get("host"), Mapping) else {}
    for key in CAPTURE_HOST_METADATA_KEYS:
        if host.get(key):
            metadata[key] = str(host[key])
    return metadata


def _declared_target_source(context: Mapping[str, Any], source: Mapping[str, Any]) -> str:
    """Label for the event's declared targets.

    Watch has no configured default question: a question, a dataset, a
    ``--session`` on the watch, or a session named by the folder is a
    per-capture choice (``explicit``). Only a session taken from the
    checkout's active ``lt session use`` context is a bounded default and
    gets the weaker ``config_default`` label.
    """

    if context.get("question_id") or context.get("dataset_ids"):
        return DECLARED_TARGET_SOURCE_EXPLICIT
    if source.get("session_source") == SESSION_SOURCE_ACTIVE:
        return DECLARED_TARGET_SOURCE_CONFIG_DEFAULT
    return DECLARED_TARGET_SOURCE_EXPLICIT


def _declared_targets(event: Mapping[str, Any], *, project_id: str | None) -> list[EntityRef]:
    """Note targets for the question, session, and datasets the event declares.

    A session taken from the active context targets only an event filed into
    the project it was verified for; otherwise it stays plain metadata
    (``watch_session_id``).
    """

    context = _context_payload(event.get("context") or {})
    return declared_targets(
        question_id=context["question_id"],
        session_id=_session_target_id(event, context["session_id"], project_id=project_id),
        dataset_ids=context["dataset_ids"],
    )


def _session_target_id(
    event: Mapping[str, Any], session_id: str | None, *, project_id: str | None
) -> str | None:
    source = event.get("source") if isinstance(event.get("source"), Mapping) else {}
    if not session_id or source.get("session_source") != SESSION_SOURCE_ACTIVE:
        return session_id
    active = {
        "session_id": session_id,
        "source": source.get(SESSION_CONTEXT_KEY),
        "project_id": source.get(SESSION_PROJECT_ID_KEY),
    }
    return session_target(active, project_id)


def _event_requests_draft(event: Mapping[str, Any]) -> bool:
    """Reserved payload.request_draft key: this event wants a graph draft.

    Lets a queuing command (e.g. `lt git snapshot --request-draft`) scope the
    draft request to its own event, so draining the shared outbox does not
    request LLM drafts for unrelated captures.
    """

    return bool(_json_mapping(event.get("payload") or {}).get("request_draft"))


def _event_source_external_id(event: Mapping[str, Any]) -> str:
    payload = validate_event(event)
    source = payload["source"]
    if source.get("external_id"):
        return str(source["external_id"])
    return f"watch:{payload['sink']}:{payload['capture_id']}:{payload['event_id']}"


def _context_payload(context: Mapping[str, Any]) -> JsonObject:
    return {
        "project_id": _optional_str(context.get("project_id")),
        "question_id": _optional_str(context.get("question_id")),
        "dataset_ids": _string_list(context.get("dataset_ids")),
        "tags": _string_list(context.get("tags")),
        "session_id": _optional_str(context.get("session_id")),
    }


def _watch_config_payload(watch: Mapping[str, Any]) -> JsonObject:
    if not isinstance(watch, Mapping):
        raise LTValidationError("watch entries must be JSON objects.")
    payload = dict(watch)
    payload["mode"] = _mode(str(payload.get("mode") or MODE_FILES))
    payload["sink"] = _sink(str(payload.get("sink") or SINK_STAGED_NOTE))
    payload["root"] = _non_empty(str(payload.get("root") or ""), "root")
    # Parse the shorthand once so both touch and scan apply the same rules.
    for key in ("include", "exclude", "dataset_ids", "tags"):
        if key in payload:
            payload[key] = _string_list(payload[key])
    return payload


def _mode(mode: str) -> str:
    resolved = mode.strip()
    if resolved not in ALLOWED_MODES:
        raise LTValidationError(f"watch mode must be one of: {', '.join(sorted(ALLOWED_MODES))}")
    return resolved


def _sink(sink: str) -> str:
    resolved = sink.strip()
    if resolved not in ALLOWED_SINKS:
        raise LTValidationError(f"watch sink must be one of: {', '.join(sorted(ALLOWED_SINKS))}")
    return resolved


def _relative_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _mapping_list(value: Any) -> list[JsonObject]:
    if value is None:
        return []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise LTValidationError("artifacts must be a list of JSON objects.")
    return [_json_mapping(item) for item in value]


def _json_mapping(value: Any) -> JsonObject:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items() if item is not None}


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, Sequence):
        return [str(item).strip() for item in value if str(item).strip()]
    raise LTValidationError("Expected a string or list of strings.")


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _non_empty(value: str, field_name: str) -> str:
    text = str(value).strip()
    if not text:
        raise LTValidationError(f"{field_name} must not be empty.")
    return text


def _safe_path_part(value: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "-" for ch in value)
    return safe.strip(".-") or "event"


def _safe_filename_part(value: str) -> str:
    safe = _safe_path_part(value)
    if len(safe) <= 48:
        return safe
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return f"{safe[:31]}-{digest}"


def _client_capture_id(value: str) -> str:
    return f"lt-watch-{hashlib.sha256(value.encode('utf-8')).hexdigest()[:32]}"


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    _outbox.write_json_atomic(path, payload)
