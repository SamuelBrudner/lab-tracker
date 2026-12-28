"""Fail-soft figure capture helpers for Lab Tracker consumer scripts."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import stat
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from lab_tracker.file_watch import open_regular_file, open_regular_file_within
from lab_tracker.instance_url import normalize_instance_base_url
from lab_tracker.models import NoteMetadataScalar
from lab_tracker_client.capture_project import (
    CaptureProject,
    capture_checkout_root,
    resolve_capture_project,
)
from lab_tracker_client.client import (
    DECLARED_TARGET_SOURCE_CONFIG_DEFAULT,
    DECLARED_TARGET_SOURCE_KEY,
    MAX_PAGE_SIZE,
    EntityRef,
    LabTracker,
    LTAPIError,
    LTConflictError,
    LTError,
    LTRecord,
    LTValidationError,
    _bytes_sha256,
    _validate_metadata,
    build_evidence_metadata,
    capture_host_metadata,
    declared_targets,
    load_connection_profile,
)
from lab_tracker_client.gitinfo import (
    DirtyState,
    HeadCommit,
    WorktreeTree,
    _reset_worktree_tree_cache_for_tests,
    git_dirty_state,
    git_head_commit,
    git_output,
    sanitize_remote_url,
    worktree_tree_id,
)
from lab_tracker_client.repo import normalize_remote
from lab_tracker_client.session_context import (
    _reset_session_hints_for_tests,
    read_active_session,
    session_target,
)

FIGURE_CAPTURE_TIMEOUT_SECONDS = 2.5
FIGURE_CIRCUIT_COOLDOWN_SECONDS = 30.0
FIGURE_PREVIEW_MAX_BYTES = 2_000_000
FIGURE_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
# Upper bound on the working-copy tree computation a plain capture runs before
# its upload; a slow git records ``capture_git_worktree_tree_error: timeout``
# instead of holding the user's save. Repeat saves hit a per-process cache.
CAPTURE_WORKTREE_TREE_TIMEOUT_SECONDS = 2.0
# SVG is deliberately absent: the server rejects image/svg+xml uploads
# (scriptable), so a default pattern for it would only produce failures.
_DEFAULT_IMAGE_PATTERNS = ("*.png", "*.jpg", "*.jpeg", "*.pdf", "*.tif", "*.tiff")
CAPTURE_OUTBOX_ENV = "LAB_TRACKER_CAPTURE_OUTBOX"
# Folder inside the watch outbox holding queued in-memory capture bytes.
QUEUED_PAYLOAD_DIRNAME = "blobs"
_RUN_CONTEXT: ContextVar[RunContext | None] = ContextVar("lab_tracker_run_context", default=None)
# True while an explicit capture helper (savefig, capture_figures) is doing the
# save itself, so an installed autotrack hook does not capture the same file
# a second time.
_AUTOTRACK_SUPPRESSED: ContextVar[bool] = ContextVar(
    "lab_tracker_autotrack_suppressed", default=False
)


@dataclass
class _BreakerState:
    """Open-circuit state for one capture endpoint."""

    open_until: float
    last_error: str = ""


# Circuit breakers are keyed by endpoint identity (normalized base URL) so a
# transient outage of endpoint A never skips a healthy capture against a
# different explicit client/endpoint B. Each entry opens for a cooldown, then
# allows a single half-open probe that either closes it (success) or re-opens
# it with a fresh cooldown (failure).
_BREAKERS: dict[str, _BreakerState] = {}
_WARNED: set[str] = set()
# autotrack fires on every save in every directory, so it captures only into
# a project a person bound for this script, shell, or checkout.
AUTOTRACK_UNBOUND_REASON = "project_unbound"
AUTOTRACK_UNBOUND_NOTICE = (
    "Lab Tracker autotrack is not capturing saves in {checkout}: {why}. Nothing was "
    "sent or queued. {remedy}"
)
AUTOTRACK_CHECKOUT_REMEDY = (
    "Bind the checkout with `lt project bind`, set LAB_TRACKER_PROJECT_ID, or pass "
    "project_id to autotrack()."
)
# Outside a git checkout there is no lt_ids.json for `lt project bind` to write.
AUTOTRACK_LOOSE_FOLDER_REMEDY = "Set LAB_TRACKER_PROJECT_ID or pass project_id to autotrack()."
# How the server refuses a declared session target, as (status, error code,
# message): one in another project (note_service.validate_target) or one that
# does not exist (shared.py's NotFoundError). Other causes share those status
# codes and error codes (a gone project, bad metadata), so all three must
# match. LAB_TRACKER_SESSION_ID is sent as a target without a project check,
# so a live save refused this way retries once without it.
SESSION_IN_OTHER_PROJECT = (422, "validation_error", "Target must belong to the same project.")
SESSION_MISSING = (404, "not_found", "Session does not exist.")
SESSION_TARGET_REJECTIONS = frozenset({SESSION_IN_OTHER_PROJECT, SESSION_MISSING})
# What the notice says about each refusal.
SESSION_REFUSAL_REASONS: dict[tuple[int, str, str], str] = {
    SESSION_IN_OTHER_PROJECT: "is not in the capture's project {project_id}",
    SESSION_MISSING: "does not exist on the server",
}
SESSION_TARGET_DROPPED_NOTICE = (
    "Lab Tracker: session {session_id} {reason}; {kind} captures in project "
    "{project_id} keep it as plain metadata, not as a session target."
)
# (session id, project id) pairs the server refused, so later saves in this
# process skip the target instead of being refused again.
_REFUSED_SESSION_TARGETS: set[tuple[str, str]] = set()
# (endpoint, project id, client capture id) -> note id of the staged note a
# capture id already made, so a re-capture in this process (a notebook cell
# re-run) finds its note without scanning the project's notes.
_CAPTURE_NOTE_IDS: dict[tuple[str, str, str], str] = {}
# A re-capture whose note is not in that cache scans at most this many notes.
CAPTURE_NOTE_LOOKUP_MAX_NOTES = 5000
# How the server words the 409 for a capture id replayed with other fields
# (note_service._ensure_matching_capture_note); any other conflict is a failure.
CAPTURE_ID_REUSE_MESSAGE = "was already used with different field(s)"
# A capture never changes a note a person curated (committed or archived).
# New bytes for such a note become a new staged capture whose metadata names
# the curated note under this key.
SUPERSEDES_CAPTURE_NOTE_KEY = "supersedes_capture_note_id"
SUPERSEDED_NOTE_STATUS_KEY = "supersedes_capture_note_status"
CAPTURE_REVISION_REASON = "curated_note_kept"
AUTOTRACK_NO_PROJECT_WHY = "that checkout is not bound to a project (no lt_ids.json)"
# A plain script is a new process on every run, so under the scripts .pth the
# unbound notice is remembered in the client config dir: each checkout (or
# loose folder) is named at most once a week, in a bounded file.
_PERSISTENT_UNBOUND_NOTICES = [False]
UNBOUND_NOTICE_FILENAME = "autotrack-notices.json"
UNBOUND_NOTICE_REPEAT_SECONDS = 7 * 24 * 3600
UNBOUND_NOTICE_MAX_ENTRIES = 256
AUTOTRACK_OUTSIDE_CHECKOUT_WHY = (
    "that folder is not inside a git checkout, so no lt_ids.json binds it to a project"
)
AUTOTRACK_WATCH_CONFIG_WHY = (
    "that checkout names its project only in its watch config, not in lt_ids.json"
)


def _first_capture_review_keys(kind: str) -> frozenset[str]:
    return frozenset({f"{kind}_no_preview", f"{kind}_preview_size_bytes"})


@dataclass(frozen=True)
class FigureCaptureResult:
    """Outcome from capturing one saved figure file."""

    action: str
    path: str
    source_external_id: str
    source_uri: str
    content_hash: str
    metadata: dict[str, NoteMetadataScalar]
    client_capture_id: str
    note: LTRecord | None = None
    no_preview: bool = False
    stale_review_bytes: bool = False
    reason: str = ""
    errors: list[str] = field(default_factory=list)
    queued_event: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": self.action,
            "path": self.path,
            "source_external_id": self.source_external_id,
            "source_uri": self.source_uri,
            "evidence_content_hash": self.content_hash,
            "metadata": dict(self.metadata),
            "client_capture_id": self.client_capture_id,
            "no_preview": self.no_preview,
            "stale_review_bytes": self.stale_review_bytes,
        }
        if self.queued_event:
            payload["queued_event"] = self.queued_event
        if self.note is not None:
            payload["note"] = self.note.to_dict()
            with suppress(AttributeError):
                payload["note_id"] = self.note.id
        if self.reason:
            payload["reason"] = self.reason
        if self.errors:
            payload["errors"] = list(self.errors)
        return payload


@dataclass(frozen=True)
class RunContext:
    """Scalar run metadata carried by figure captures for a bounded time."""

    captured_at: str
    expires_at: float
    run_id: str = ""
    git_commit: str = ""
    git_commit_error: str = ""
    git_dirty: bool | None = False
    git_status_error: str = ""
    repo_remote_url: str = ""
    code_file: str = ""
    code_symbol: str = ""
    code_line: int = 0
    code_region_hash: str = ""
    extra: dict[str, NoteMetadataScalar] = field(default_factory=dict)
    # The working copy's git tree id when the context opened (identity for
    # uncommitted code), or the marker saying why it is unknown.
    git_worktree_tree: str = ""
    git_worktree_tree_error: str = ""

    def expired(self) -> bool:
        return time.monotonic() >= self.expires_at

    def to_metadata(self) -> dict[str, NoteMetadataScalar]:
        metadata: dict[str, NoteMetadataScalar] = {"run_captured_at": self.captured_at}
        if self.git_dirty is None:
            # Unknown is never reported as clean; the marker says why.
            metadata["run_git_status_error"] = self.git_status_error or "unknown"
        else:
            metadata["run_git_dirty"] = self.git_dirty
        if self.run_id:
            metadata["run_id"] = self.run_id
        if self.git_commit:
            metadata["run_git_commit"] = self.git_commit
        elif self.git_commit_error:
            metadata["run_git_commit_error"] = self.git_commit_error
        metadata.update(
            WorktreeTree(
                tree=self.git_worktree_tree, error=self.git_worktree_tree_error
            ).as_fields("run_git_worktree_tree")
        )
        if self.repo_remote_url:
            metadata["run_repo_remote_url"] = self.repo_remote_url
        if self.code_file:
            metadata["run_code_file"] = self.code_file
        if self.code_symbol:
            metadata["run_code_symbol"] = self.code_symbol
        if self.code_line:
            metadata["run_code_line"] = self.code_line
        if self.code_region_hash:
            metadata["run_code_region_hash"] = self.code_region_hash
        for key, value in self.extra.items():
            metadata[f"run_{key}"] = value
        return metadata


class _RunContextManager:
    def __init__(self, context: RunContext) -> None:
        self._context = context
        self._token: Any = None

    def __enter__(self) -> RunContext:
        self._token = _RUN_CONTEXT.set(self._context)
        return self._context

    def __exit__(self, *_: object) -> None:
        if self._token is not None:
            _RUN_CONTEXT.reset(self._token)


@dataclass(frozen=True)
class _PreviewPayload:
    payload: bytes
    path: Path
    content_type: str
    no_preview: bool

    @property
    def size_bytes(self) -> int:
        return len(self.payload)


_FileSnapshot = dict[Path, tuple[int, int, int, int]]


class CaptureContext:
    """Context manager returned by capture()/capture_figures().

    Snapshots matching files under ``root`` on enter and captures any that are
    created or modified inside the body. Format-agnostic: ``kind`` only labels
    the evidence (provider/adapter/metadata namespace); bytes are never
    interpreted, and anything over the upload cap degrades to a pointer note.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        patterns: Iterable[str] = _DEFAULT_IMAGE_PATTERNS,
        kind: str = "figure",
        recursive: bool = True,
        client: LabTracker | None = None,
        project_id: str | None = None,
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        logical_prefix: str | None = None,
        preview_max_bytes: int = FIGURE_PREVIEW_MAX_BYTES,
        version_every_change: bool = False,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.patterns = tuple(patterns)
        self.kind = kind
        self.recursive = recursive
        self.client = client
        self.project_id = project_id
        self.metadata = metadata
        self.logical_prefix = logical_prefix
        self.preview_max_bytes = preview_max_bytes
        self.version_every_change = version_every_change
        self.results: list[FigureCaptureResult] = []
        self.errors: list[str] = []
        self._snapshot: _FileSnapshot = {}
        self._suppress_token: Any = None

    def __enter__(self) -> CaptureContext:
        self._snapshot = _snapshot_files(self.root, self.patterns, recursive=self.recursive)
        self._suppress_token = _AUTOTRACK_SUPPRESSED.set(True)
        return self

    def __exit__(self, *_: object) -> bool:
        _AUTOTRACK_SUPPRESSED.reset(self._suppress_token)
        try:
            after = _snapshot_files(self.root, self.patterns, recursive=self.recursive)
            for path, fingerprint in sorted(after.items(), key=lambda item: item[0].as_posix()):
                if self._snapshot.get(path) == fingerprint:
                    continue
                logical_id = _capture_context_logical_id(
                    path,
                    root=self.root,
                    logical_prefix=self.logical_prefix,
                )
                self.results.append(
                    _capture_saved_figure(
                        fig=None,
                        path=path,
                        capture_root=self.root,
                        client=self.client,
                        project_id=self.project_id,
                        logical_id=logical_id,
                        metadata=self.metadata,
                        preview_max_bytes=self.preview_max_bytes,
                        version_every_change=self.version_every_change,
                        kind=self.kind,
                    )
                )
        except Exception as exc:  # pragma: no cover - defensive guard for body exceptions.
            self.errors.append(str(exc))
            _warn_once(
                "capture-figures-scan",
                f"Lab Tracker figure capture could not scan saved figures: {exc}",
            )
        return False


# Back-compat alias: figure capture is now one kind of the generic CaptureContext.
FigureCaptureContext = CaptureContext


def run_context(
    *,
    ttl_seconds: float = 1800,
    extra: Mapping[str, NoteMetadataScalar] | None = None,
) -> _RunContextManager:
    """Return a context manager that adds run metadata to figure captures."""

    resolved_extra = dict(_validate_metadata(extra) or {})
    pointer = _run_code_pointer()
    head = git_head_commit(None)
    git_commit = head.commit
    dirty_state = _git_dirty_state(head)
    worktree = worktree_tree_id(None)
    context = RunContext(
        captured_at=datetime.now(timezone.utc).isoformat(),
        expires_at=time.monotonic() + max(0.0, float(ttl_seconds)),
        run_id=uuid.uuid4().hex,
        git_commit=git_commit,
        git_commit_error=head.error,
        git_dirty=dirty_state.dirty,
        git_status_error=dirty_state.error,
        repo_remote_url=_credential_free_repo_remote(
            _git_output("config", "--get", "remote.origin.url")
        ),
        code_file=str(pointer.get("code_file", "")),
        code_symbol=str(pointer.get("code_symbol", "")),
        code_line=int(pointer.get("code_line", 0) or 0),
        code_region_hash=str(pointer.get("code_region_hash", "")),
        extra=resolved_extra,
        git_worktree_tree=worktree.tree,
        git_worktree_tree_error=worktree.error,
    )
    return _RunContextManager(context)


def _run_code_pointer() -> dict[str, NoteMetadataScalar]:
    """Best-effort repo-relative code pointer for the run's call site.

    Walks past frames inside this module so it lands on the user's code that
    opened the run context. Fail-soft: returns whatever it could resolve.
    """

    pointer: dict[str, NoteMetadataScalar] = {}
    frame: Any = None
    with suppress(Exception):
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_filename == __file__:
            frame = frame.f_back
    if frame is None:
        return pointer
    with suppress(Exception):
        filename = frame.f_code.co_filename
        lineno = int(frame.f_lineno)
        symbol = getattr(frame.f_code, "co_qualname", None) or frame.f_code.co_name
        relative = _repo_relative_file(filename)
        if relative:
            pointer["code_file"] = relative
        if symbol:
            pointer["code_symbol"] = str(symbol)
        if lineno:
            pointer["code_line"] = lineno
        region = _code_region_hash(filename, lineno)
        if region:
            pointer["code_region_hash"] = region
    return pointer


def _repo_relative_file(filename: str) -> str:
    with suppress(Exception):
        path = Path(filename).resolve()
        toplevel = _git_output("rev-parse", "--show-toplevel")
        if toplevel:
            with suppress(ValueError):
                return path.relative_to(Path(toplevel).resolve()).as_posix()
        return path.name
    return ""


def _code_region_hash(filename: str, lineno: int, *, context_lines: int = 3) -> str:
    with suppress(Exception):
        lines = Path(filename).read_text(encoding="utf-8", errors="replace").splitlines()
        if not lines:
            return ""
        start = max(0, lineno - 1 - context_lines)
        end = min(len(lines), lineno + context_lines)
        region = "\n".join(lines[start:end])
        if region:
            return hashlib.sha256(region.encode("utf-8")).hexdigest()
    return ""


def savefig(
    fig: Any,
    path: str | Path,
    *,
    client: LabTracker | None = None,
    project_id: str | None = None,
    logical_id: str | None = None,
    metadata: Mapping[str, NoteMetadataScalar] | None = None,
    preview_max_bytes: int = FIGURE_PREVIEW_MAX_BYTES,
    version_every_change: bool = False,
    **savefig_kwargs: Any,
) -> FigureCaptureResult:
    """Save a figure, then fail-soft capture the saved artifact in Lab Tracker."""

    resolved_path = Path(path).expanduser()
    if fig is not None:
        token = _AUTOTRACK_SUPPRESSED.set(True)
        try:
            fig.savefig(resolved_path, **savefig_kwargs)
        finally:
            _AUTOTRACK_SUPPRESSED.reset(token)
    return _capture_saved_figure(
        fig=fig,
        path=resolved_path,
        client=client,
        project_id=project_id,
        logical_id=logical_id,
        metadata=metadata,
        preview_max_bytes=preview_max_bytes,
        version_every_change=version_every_change,
    )


def capture_figures(
    root: str | Path = ".",
    *,
    patterns: Iterable[str] = _DEFAULT_IMAGE_PATTERNS,
    recursive: bool = True,
    client: LabTracker | None = None,
    project_id: str | None = None,
    metadata: Mapping[str, NoteMetadataScalar] | None = None,
    logical_prefix: str | None = None,
    preview_max_bytes: int = FIGURE_PREVIEW_MAX_BYTES,
    version_every_change: bool = False,
) -> FigureCaptureContext:
    """Capture changed image files below root. See ``capture`` for logical prefixes."""

    return CaptureContext(
        root,
        patterns=patterns,
        kind="figure",
        recursive=recursive,
        client=client,
        project_id=project_id,
        metadata=metadata,
        logical_prefix=logical_prefix,
        preview_max_bytes=preview_max_bytes,
        version_every_change=version_every_change,
    )


def capture(
    root: str | Path,
    *,
    patterns: Iterable[str],
    kind: str,
    recursive: bool = True,
    client: LabTracker | None = None,
    project_id: str | None = None,
    metadata: Mapping[str, NoteMetadataScalar] | None = None,
    logical_prefix: str | None = None,
    preview_max_bytes: int = FIGURE_PREVIEW_MAX_BYTES,
    version_every_change: bool = False,
) -> CaptureContext:
    """Capture any files matching ``patterns`` written inside the context body.

    Format-agnostic staged-evidence capture (csv, html, pickle, ...). ``patterns``
    and ``kind`` are required: ``patterns`` keeps the watch bounded (no implicit
    whole-tree walk) and ``kind`` labels the evidence. Files over the upload cap
    become pointer notes; bytes are never interpreted. For directory stores
    (zarr) or large data, use ``lt watch`` instead.

    By default, a file's resolved URI identifies it across capture folders.
    Set ``logical_prefix`` to use a stable namespace plus the relative path
    instead, or pass an empty string for the previous relative-only IDs.
    """

    patterns = tuple(patterns)
    if not patterns:
        raise LTValidationError("capture() requires at least one file pattern.")
    if not str(kind).strip():
        raise LTValidationError("capture() requires a non-empty kind.")
    return CaptureContext(
        root,
        patterns=patterns,
        kind=str(kind).strip(),
        recursive=recursive,
        client=client,
        project_id=project_id,
        metadata=metadata,
        logical_prefix=logical_prefix,
        preview_max_bytes=preview_max_bytes,
        version_every_change=version_every_change,
    )


def capture_figure_bytes(
    payload: bytes,
    *,
    filename: str,
    anchor: str | Path,
    source_uri: str,
    logical_id: str,
    fig: Any = None,
    client: LabTracker | None = None,
    project_id: str | None = None,
    metadata: Mapping[str, NoteMetadataScalar] | None = None,
    preview_max_bytes: int = FIGURE_PREVIEW_MAX_BYTES,
    version_every_change: bool = False,
    require_bound_project: bool = False,
) -> FigureCaptureResult:
    """Fail-soft capture of figure bytes that were never saved to a file.

    For a figure a notebook displayed inline or a script only showed:
    ``filename`` names the capture (its suffix sets the content type),
    ``anchor`` is the folder whose checkout binds the project (the notebook's
    or script's), and ``source_uri`` points at where the figure was seen.
    Nothing is written to disk on a live capture; only when the server is
    unreachable are the bytes kept in the watch outbox's ``blobs/`` folder so
    the queued event can deliver them on the next sync.
    """

    return _capture_saved_figure(
        fig=fig,
        path=Path(anchor).expanduser() / Path(filename).name,
        client=client,
        project_id=project_id,
        logical_id=logical_id,
        metadata=metadata,
        preview_max_bytes=preview_max_bytes,
        version_every_change=version_every_change,
        require_bound_project=require_bound_project,
        payload=bytes(payload),
        source_uri=source_uri,
    )


def _capture_saved_figure(
    *,
    fig: Any,
    path: str | Path,
    client: LabTracker | None,
    project_id: str | None,
    logical_id: str | None,
    metadata: Mapping[str, NoteMetadataScalar] | None,
    preview_max_bytes: int,
    version_every_change: bool,
    kind: str = "figure",
    require_bound_project: bool = False,
    payload: bytes | None = None,
    source_uri: str | None = None,
    capture_root: Path | None = None,
) -> FigureCaptureResult:
    """Capture one saved file, fail-soft.

    ``require_bound_project`` (set by ``autotrack``) skips the save, sending
    and queueing nothing, unless its project comes from an explicit argument,
    ``LAB_TRACKER_PROJECT_ID``, or the saved file's checkout binding.
    ``payload`` and ``source_uri`` (see :func:`capture_figure_bytes`) capture
    in-memory bytes named by ``path`` instead of reading a file there.
    """

    resolved_path = Path(path).expanduser()
    result_defaults: dict[str, Any] = {
        "action": "failed",
        "path": str(resolved_path),
        "source_external_id": "",
        "source_uri": "",
        "content_hash": "",
        "metadata": {},
        "client_capture_id": "",
    }
    endpoint_key = _capture_endpoint_key(client)
    try:
        capture_project = resolve_capture_project(resolved_path, project_id=project_id)
        if require_bound_project and (capture_project is None or not capture_project.bound):
            _warn_unbound_autotrack(resolved_path, capture_project)
            return FigureCaptureResult(
                **{**result_defaults, "action": "skipped", "reason": AUTOTRACK_UNBOUND_REASON}
            )
        bound_project_id = capture_project.project_id if capture_project else None
        if payload is not None:
            file_size = len(payload)
            full_payload = payload if file_size <= FIGURE_UPLOAD_MAX_BYTES else None
            content_hash = _bytes_sha256(payload)
        else:
            file_size, full_payload, content_hash = _read_capture_file(resolved_path, capture_root)
        if file_size <= 0:
            raise LTValidationError(f"Captured {kind} file must not be empty.")
        if capture_root is None:
            resolved_path = resolved_path.resolve()
        source_uri = source_uri or resolved_path.as_uri()
        client_capture_id = _client_capture_id(
            resolved_path,
            logical_id=logical_id,
            content_hash=content_hash if version_every_change else None,
            kind=kind,
        )
        base_metadata = _base_figure_metadata(
            path=resolved_path,
            source_uri=source_uri,
            source_external_id=client_capture_id,
            content_hash=content_hash,
            payload_size=file_size,
            metadata=metadata,
            kind=kind,
        )
        result_defaults.update(
            {
                "path": str(resolved_path),
                "source_external_id": client_capture_id,
                "source_uri": source_uri,
                "content_hash": content_hash,
                "metadata": base_metadata,
                "client_capture_id": client_capture_id,
            }
        )
        session = read_active_session()

        def prepare_preview() -> _PreviewPayload:
            return _preview_payload(
                fig=fig,
                path=resolved_path,
                full_payload=full_payload,
                full_size_bytes=file_size,
                max_bytes=preview_max_bytes,
                source_uri=source_uri,
                content_hash=content_hash,
            )

        revision_id = _client_capture_id(
            resolved_path, logical_id=logical_id, content_hash=content_hash, kind=kind
        )
        if _breaker_blocks(endpoint_key):
            remaining = _figure_circuit_state().get(endpoint_key or "", 0.0)
            _warn_once(
                f"circuit-open:{endpoint_key}",
                f"Lab Tracker figure capture is paused for {endpoint_key} after a "
                f"connection or timeout failure (retrying in ~{remaining:.0f}s).",
            )
            queued = _queue_capture_offline(
                path=resolved_path,
                kind=kind,
                project_id=_queue_project_id(client, bound_project_id, endpoint_key),
                session=session,
                client_capture_id=client_capture_id,
                content_hash=content_hash,
                metadata=base_metadata,
                reason="circuit_open",
                preview=prepare_preview(),
                preview_max_bytes=preview_max_bytes,
                in_memory=payload is not None,
                revision_id=revision_id,
                source_uri=source_uri,
            )
            if queued is not None:
                return FigureCaptureResult(
                    **{
                        **result_defaults,
                        "action": "queued",
                        "reason": "offline_queued",
                        "queued_event": str(queued),
                    }
                )
            return FigureCaptureResult(
                **{**result_defaults, "action": "skipped", "reason": "circuit_open"}
            )
        resolved_client, resolved_project_id, close_client = _resolve_capture_client(
            client=client,
            project_id=bound_project_id,
        )
        if resolved_client is None or resolved_project_id is None:
            _warn_once(
                "unconfigured",
                "Lab Tracker figure capture is unconfigured; set project/API settings "
                "or pass a client.",
            )
            return FigureCaptureResult(
                **{**result_defaults, "action": "skipped", "reason": "unconfigured"}
            )
        # The active session is a declared target, exactly as `lt watch` passes
        # its declared ids, but only in the project it was verified for.
        targets = declared_targets(
            session_id=_unrefused_session_target(session, resolved_project_id)
        )
        if targets:
            # The active session is a checkout or shell default.
            base_metadata[DECLARED_TARGET_SOURCE_KEY] = DECLARED_TARGET_SOURCE_CONFIG_DEFAULT
        try:
            # Clamp the capture request without mutating the shared client's
            # timeout: pass a per-request timeout so concurrent captures cannot
            # race on client._client.timeout.
            capture_timeout = _clamped_timeout(
                getattr(getattr(resolved_client, "_client", None), "timeout", None)
            )
            preview = prepare_preview()
            try:
                return _deliver_capture(
                    resolved_client,
                    project_id=resolved_project_id,
                    kind=kind,
                    preview=preview,
                    targets=targets,
                    result_defaults=result_defaults,
                    revision_id=revision_id,
                    capture_timeout=capture_timeout,
                )
            except Exception as exc:
                if not _is_transport_failure(exc):
                    raise
                # The server never answered the upload: keep the capture in the
                # checkout's outbox so `lt outbox sync` (or the scheduled watch
                # run) delivers it later instead of losing the save.
                _trip_circuit(endpoint_key, str(exc))
                queued = _queue_capture_offline(
                    path=resolved_path,
                    kind=kind,
                    project_id=resolved_project_id,
                    session=session,
                    client_capture_id=client_capture_id,
                    content_hash=content_hash,
                    metadata=base_metadata,
                    reason=str(exc),
                    preview=preview,
                    preview_max_bytes=preview_max_bytes,
                    in_memory=payload is not None,
                    revision_id=revision_id,
                    source_uri=source_uri,
                )
                if queued is None:
                    raise
                _warn_once(
                    f"queued:{endpoint_key}",
                    f"Lab Tracker is unreachable ({exc}); the {kind} capture was queued "
                    f"in {queued.parent} for a later `lt outbox sync`.",
                )
                return FigureCaptureResult(
                    **{
                        **result_defaults,
                        "action": "queued",
                        "reason": "offline_queued",
                        "errors": [str(exc)],
                        "queued_event": str(queued),
                    }
                )
        finally:
            if close_client:
                resolved_client.close()
    except Exception as exc:
        if _is_transport_failure(exc):
            _trip_circuit(endpoint_key, str(exc))
        # Keyed by cause: a repeat of the same failure is printed once, but a
        # later failure with a different cause is never hidden behind it.
        _warn_once(
            f"capture-failed:{type(exc).__name__}:{exc}",
            f"Lab Tracker figure capture failed: {exc}",
        )
        return FigureCaptureResult(
            **{
                **result_defaults,
                "action": "failed",
                "reason": "capture_failed",
                "errors": [str(exc)],
            }
        )


_Upload = Callable[[dict[str, NoteMetadataScalar], list[EntityRef]], tuple[LTRecord, int]]


def _deliver_capture(
    client: LabTracker,
    *,
    project_id: str,
    kind: str,
    preview: _PreviewPayload,
    targets: list[EntityRef],
    result_defaults: dict[str, Any],
    revision_id: str,
    capture_timeout: Any = None,
) -> FigureCaptureResult:
    """Apply the same review and revision rules to a live save or a queued one."""

    endpoint_key = _capture_endpoint_key(client)
    source_uri = result_defaults["source_uri"]
    client_capture_id = result_defaults["client_capture_id"]
    content_hash = result_defaults["content_hash"]
    upload_metadata = dict(result_defaults["metadata"])
    upload_metadata.update(
        {
            f"{kind}_no_preview": preview.no_preview,
            f"{kind}_preview_size_bytes": preview.size_bytes,
            f"{kind}_review_bytes_stale": False,
            f"{kind}_observed_at_current": upload_metadata["evidence_source_observed_at"],
        }
    )

    def upload_as(capture_id: str) -> _Upload:
        def upload(
            metadata: dict[str, NoteMetadataScalar], upload_targets: list[EntityRef]
        ) -> tuple[LTRecord, int]:
            return client._upload_note_file_payload_with_status(
                project_id=project_id,
                path=preview.path,
                payload=preview.payload,
                metadata=metadata,
                status="staged",
                content_type=preview.content_type,
                client_capture_id=capture_id,
                targets=upload_targets,
                timeout=capture_timeout,
            )

        return upload

    upload = upload_as(client_capture_id)

    try:
        note, status_code, upload_metadata = _upload_with_session_fallback(
            upload,
            metadata=upload_metadata,
            targets=targets,
            project_id=project_id,
            kind=kind,
        )
    except LTConflictError as conflict:
        # A re-capture under the same capture id differs from the first
        # upload at least in its observed-at time, so the server refuses
        # the replay; coalesce into the note that capture id made.
        existing_note = (
            _existing_capture_note(
                client,
                endpoint_key=endpoint_key,
                project_id=project_id,
                client_capture_id=client_capture_id,
                content_hash=content_hash,
                timeout=capture_timeout,
            )
            if CAPTURE_ID_REUSE_MESSAGE in str(conflict.error_message or conflict)
            else None
        )
        if existing_note is None:
            raise
        note, status_code = existing_note, 200
    # The endpoint answered: close any open breaker for it.
    _close_circuit(endpoint_key)
    _remember_capture_note(
        endpoint_key,
        project_id,
        client_capture_id,
        note,
        content_hash=content_hash if status_code == 201 else None,
    )
    if (
        status_code == 200
        and not _note_is_staged(note)
        and _stored_content_hash(note) not in {"", content_hash}
        and revision_id != client_capture_id
    ):
        # The note a person committed or archived stays as it is;
        # the new bytes enter review as their own staged capture.
        return _capture_curated_revision(
            client=client,
            upload=upload_as(revision_id),
            curated=note,
            revision_id=revision_id,
            upload_metadata=upload_metadata,
            targets=targets,
            endpoint_key=endpoint_key,
            project_id=project_id,
            result_defaults=result_defaults,
            content_hash=content_hash,
            no_preview=preview.no_preview,
            kind=kind,
            timeout=capture_timeout,
        )
    if status_code == 200:
        return _coalesced_result(
            client=client,
            project_id=project_id,
            note=note,
            result_defaults=result_defaults,
            current_metadata=upload_metadata,
            content_hash=content_hash,
            source_uri=source_uri,
            source_external_id=client_capture_id,
            no_preview=preview.no_preview,
            kind=kind,
            timeout=capture_timeout,
        )
    return FigureCaptureResult(
        **{
            **result_defaults,
            "action": "imported",
            "metadata": upload_metadata,
            "note": note,
            "no_preview": preview.no_preview,
        }
    )


def _note_is_staged(note: Mapping[str, Any]) -> bool:
    """Whether a capture may still update ``note`` (a person has not curated it)."""

    return str(note.get("status") or "") == "staged"


def _stored_content_hash(note: Mapping[str, Any]) -> str:
    metadata = note.get("metadata")
    return str(metadata.get("evidence_content_hash") or "") if isinstance(metadata, Mapping) else ""


def _capture_curated_revision(
    *,
    client: LabTracker,
    upload: _Upload,
    curated: LTRecord,
    revision_id: str,
    upload_metadata: dict[str, NoteMetadataScalar],
    targets: list[EntityRef],
    endpoint_key: str | None,
    project_id: str,
    result_defaults: dict[str, Any],
    content_hash: str,
    no_preview: bool,
    kind: str,
    timeout: Any,
) -> FigureCaptureResult:
    """File new bytes for a curated note as a new staged note (the versioned id).

    The curated note is never written. The new note's capture id is the base
    id plus a content-hash suffix (the ``version_every_change`` scheme), so a
    later identical re-save coalesces onto it; this path never recurses.
    """

    metadata = dict(upload_metadata)
    metadata.update(
        {
            "evidence_source_external_id": revision_id,
            f"{kind}_source_external_id_current": revision_id,
            f"{kind}_client_capture_id": revision_id,
            SUPERSEDES_CAPTURE_NOTE_KEY: str(curated.get("note_id") or ""),
            SUPERSEDED_NOTE_STATUS_KEY: str(curated.get("status") or ""),
        }
    )
    defaults = {
        **result_defaults,
        "source_external_id": revision_id,
        "client_capture_id": revision_id,
        "reason": CAPTURE_REVISION_REASON,
    }
    try:
        note, status_code, metadata = _upload_with_session_fallback(
            upload, metadata=metadata, targets=targets, project_id=project_id, kind=kind
        )
    except LTConflictError as conflict:
        if CAPTURE_ID_REUSE_MESSAGE not in str(conflict.error_message or conflict):
            raise
        existing = _existing_capture_note(
            client,
            endpoint_key=endpoint_key,
            project_id=project_id,
            client_capture_id=revision_id,
            content_hash=content_hash,
            timeout=timeout,
        )
        if existing is None:
            raise
        note, status_code = existing, 200
    _remember_capture_note(endpoint_key, project_id, revision_id, note, content_hash=content_hash)
    action = "coalesced" if status_code == 200 else "imported"
    return FigureCaptureResult(
        **{
            **defaults,
            "action": action,
            "metadata": metadata,
            "note": note,
            "no_preview": no_preview,
        }
    )


def _confirm_capture_note(
    note: LTRecord, project_id: str, capture_id: str, *, content_hash: str | None = None
) -> str:
    """A stale reply must never identify the next note to update or draft."""
    note_id = note.get("note_id")
    if not isinstance(note_id, str) or not note_id.strip():
        raise LTValidationError("The capture reply did not identify a saved note.")
    if (
        str(note.get("project_id", project_id)).lower() != str(project_id).lower()
        or note.get("client_capture_id", capture_id) != capture_id
    ):
        raise LTValidationError("The reply names another project or capture.")
    # Legacy replies can omit metadata. A coalesced note retains its first
    # review image, so only a new note or a versioned revision must match bytes.
    metadata = note.get("metadata")
    if isinstance(metadata, Mapping) and (
        metadata.get("evidence_source_external_id", capture_id) != capture_id
        or (content_hash and metadata.get("evidence_content_hash", content_hash) != content_hash)
    ):
        raise LTValidationError("The reply names another capture or image.")
    return note_id


def _remember_capture_note(
    endpoint_key: str | None,
    project_id: str,
    client_capture_id: str,
    note: LTRecord,
    *,
    content_hash: str | None,
) -> None:
    key = (endpoint_key or "", str(project_id), client_capture_id)
    _CAPTURE_NOTE_IDS[key] = _confirm_capture_note(
        note, project_id, client_capture_id, content_hash=content_hash
    )


def _existing_capture_note(
    client: LabTracker,
    *,
    endpoint_key: str | None,
    project_id: str,
    client_capture_id: str,
    content_hash: str,
    timeout: Any,
) -> LTRecord | None:
    """The staged note ``client_capture_id`` already made in ``project_id``, if any.

    Tries the note this process remembers for it, then the project's notes
    carrying this content hash (an unchanged re-save), then up to
    :data:`CAPTURE_NOTE_LOOKUP_MAX_NOTES` of the project's notes.
    """

    remembered = _CAPTURE_NOTE_IDS.get((endpoint_key or "", str(project_id), client_capture_id))
    if remembered:
        try:
            note: LTRecord | None = client._data_record(
                client._request("GET", f"/notes/{remembered}", timeout=timeout)
            )
        except LTError:
            note = None
        if (
            note is not None
            and note.get("note_id") == remembered
            and note.get("client_capture_id") == client_capture_id
        ):
            return note
    for params in (
        {"project_id": str(project_id), "evidence_content_hash": content_hash},
        {"project_id": str(project_id)},
    ):
        offset = 0
        while offset < CAPTURE_NOTE_LOOKUP_MAX_NOTES:
            page = client._request(
                "GET",
                "/notes",
                params={**params, "limit": MAX_PAGE_SIZE, "offset": offset},
                timeout=timeout,
            )
            data = page.get("data")
            items = data if isinstance(data, list) else []
            for item in items:
                if isinstance(item, Mapping) and item.get("client_capture_id") == (
                    client_capture_id
                ):
                    return LTRecord(item)
            if len(items) < MAX_PAGE_SIZE:
                break
            offset += len(items)
    return None


def _capture_instant(value: object) -> datetime | None:
    if isinstance(value, str):
        with suppress(ValueError, OSError, OverflowError):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    return None


def _coalesced_result(
    *,
    client: LabTracker,
    project_id: str,
    note: LTRecord,
    result_defaults: dict[str, Any],
    current_metadata: dict[str, NoteMetadataScalar],
    content_hash: str,
    source_uri: str,
    source_external_id: str,
    no_preview: bool,
    kind: str = "figure",
    timeout: Any = None,
) -> FigureCaptureResult:
    note_metadata = note.get("metadata")
    existing_metadata = dict(note_metadata) if isinstance(note_metadata, Mapping) else {}
    existing_hash = str(existing_metadata.get("evidence_content_hash") or "")
    stale_review_bytes = bool(existing_hash and existing_hash != content_hash)
    # Only a staged note is ever patched: a capture never rewrites a note a
    # person committed or archived (the caller files new bytes separately).
    current_hash = existing_metadata.get(f"{kind}_content_hash_current") or existing_hash
    # Delivery can lag capture. A delayed event must not rewind the current
    # digest, including when the most recent save restored the review bytes.
    time_key = f"{kind}_observed_at_current"
    previous = _capture_instant(
        existing_metadata.get(time_key) or existing_metadata.get("evidence_source_observed_at")
    )
    incoming = _capture_instant(current_metadata.get(time_key))
    older = previous is not None and incoming is not None and incoming <= previous
    if older:
        stale_review_bytes = bool(existing_hash and current_hash != existing_hash)
    if (
        not _note_is_staged(note)
        or not existing_hash
        or older
        or (current_hash == content_hash and previous is None)
    ):
        return FigureCaptureResult(
            **{
                **result_defaults,
                "action": "coalesced",
                "metadata": existing_metadata if older else current_metadata,
                "note": note,
                "no_preview": no_preview,
                "stale_review_bytes": stale_review_bytes,
            }
        )
    merged_metadata = _merge_current_metadata(
        existing_metadata=existing_metadata,
        current_metadata=current_metadata,
        content_hash=content_hash,
        source_uri=source_uri,
        source_external_id=source_external_id,
        stale_review_bytes=stale_review_bytes,
        kind=kind,
    )
    try:
        updated = client._patch_note_metadata(
            note["note_id"], merged_metadata, status="staged", timeout=timeout
        )
    except Exception as exc:
        if _is_transport_failure(exc):
            _trip_circuit(_capture_endpoint_key(client), str(exc))
        return FigureCaptureResult(
            **{
                **result_defaults,
                "action": "coalesced",
                "metadata": merged_metadata,
                "note": note,
                "no_preview": no_preview,
                "stale_review_bytes": stale_review_bytes,
                "reason": "metadata_patch_failed",
                "errors": [str(exc)],
            }
        )
    if _confirm_capture_note(updated, project_id, source_external_id) != note["note_id"]:
        raise LTValidationError("The capture update reply names another note.")
    return FigureCaptureResult(
        **{
            **result_defaults,
            "action": "coalesced",
            "metadata": merged_metadata,
            "note": updated,
            "no_preview": no_preview,
            "stale_review_bytes": stale_review_bytes,
        }
    )


def _base_figure_metadata(
    *,
    path: Path,
    source_uri: str,
    source_external_id: str,
    content_hash: str,
    payload_size: int,
    metadata: Mapping[str, NoteMetadataScalar] | None,
    kind: str = "figure",
) -> dict[str, NoteMetadataScalar]:
    merged = dict(_validate_metadata(metadata) or {})
    merged.update(capture_host_metadata())
    context = _active_run_context()
    if context is not None:
        merged.update(context.to_metadata())
    merged.update(_capture_worktree_metadata(path))
    session = read_active_session()
    if session and session.get("session_id"):
        merged["capture_session_id"] = str(session["session_id"])
        merged["capture_session_link_code"] = str(session.get("link_code") or "")
        merged["capture_session_source"] = str(session.get("source") or "")
    evidence = build_evidence_metadata(
        source_provider=f"local-{kind}",
        source_uri=source_uri,
        source_external_id=source_external_id,
        content_hash=content_hash,
        capture_kind=kind,
        adapter=f"lab-tracker-client-{kind}",
        title=path.name,
        metadata=merged,
    )
    evidence.update(
        {
            "content_hash_current": content_hash,
            f"{kind}_content_hash_current": content_hash,
            f"{kind}_source_uri_current": source_uri,
            f"{kind}_source_external_id_current": source_external_id,
            f"{kind}_client_capture_id": source_external_id,
            f"{kind}_full_size_bytes": payload_size,
        }
    )
    return evidence


def _capture_worktree_metadata(path: Path) -> dict[str, NoteMetadataScalar]:
    """``capture_git_worktree_tree`` for a file saved inside a git checkout.

    The tree is the saving checkout's working copy *without the saved file
    itself* (an output is not the code that produced it), so re-saving the
    same figure reuses the cached tree. Outside a checkout it is ``{}``; any
    failure is at most an error marker, never a failed capture.
    """

    try:
        worktree = worktree_tree_id(
            path.parent, exclude=(path,), timeout=CAPTURE_WORKTREE_TREE_TIMEOUT_SECONDS
        )
        return worktree.as_fields("capture_git_worktree_tree")
    except Exception:  # noqa: BLE001 - code identity is optional; the capture is not.
        return {}


def _merge_current_metadata(
    *,
    existing_metadata: Mapping[str, Any],
    current_metadata: Mapping[str, NoteMetadataScalar],
    content_hash: str,
    source_uri: str,
    source_external_id: str,
    stale_review_bytes: bool,
    kind: str = "figure",
) -> dict[str, NoteMetadataScalar]:
    first_capture_keys = _first_capture_review_keys(kind)
    merged: dict[str, NoteMetadataScalar] = {
        str(key): value
        for key, value in existing_metadata.items()
        if isinstance(value, (str, bool, int, float))
    }
    for key, value in current_metadata.items():
        # The note's targets still belong to its first save. A later edit
        # can update the current bytes, but it cannot relabel those links.
        if (
            key.startswith(("capture_session_", "watch_session_"))
            or key == DECLARED_TARGET_SOURCE_KEY
        ):
            continue
        if key.startswith("evidence_") and key in merged:
            continue
        if key in first_capture_keys and key in merged:
            continue
        merged[key] = value
    merged.update(
        {
            "content_hash_current": content_hash,
            f"{kind}_content_hash_current": content_hash,
            f"{kind}_source_uri_current": source_uri,
            f"{kind}_source_external_id_current": source_external_id,
            f"{kind}_review_bytes_stale": stale_review_bytes,
        }
    )
    return merged


def _preview_payload(
    *,
    fig: Any,
    path: Path,
    full_payload: bytes | None,
    full_size_bytes: int,
    max_bytes: int,
    source_uri: str,
    content_hash: str,
) -> _PreviewPayload:
    resolved_max_bytes = max(1, min(int(max_bytes), FIGURE_UPLOAD_MAX_BYTES))
    if full_payload is not None and len(full_payload) <= resolved_max_bytes:
        return _PreviewPayload(
            payload=full_payload,
            path=path,
            content_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            no_preview=False,
        )
    rendered = _render_downscaled_png(fig, max_bytes=resolved_max_bytes)
    if rendered is not None and len(rendered) <= resolved_max_bytes:
        return _PreviewPayload(
            payload=rendered,
            path=path.with_suffix(path.suffix + ".preview.png"),
            content_type="image/png",
            no_preview=False,
        )
    _warn_once(
        "preview-unavailable",
        "Lab Tracker figure capture could not render a bounded preview; "
        "the file exceeds the upload cap or matplotlib/Pillow is unavailable. "
        "Uploading a pointer note.",
    )
    pointer = "\n".join(
        [
            "Lab Tracker figure pointer",
            f"source_uri: {source_uri}",
            f"evidence_content_hash: {content_hash}",
            f"full_size_bytes: {full_size_bytes}",
            "",
        ]
    ).encode("utf-8")
    return _PreviewPayload(
        payload=pointer,
        path=path.with_suffix(path.suffix + ".pointer.txt"),
        content_type="text/plain",
        no_preview=True,
    )


def _render_downscaled_png(fig: Any, *, max_bytes: int) -> bytes | None:
    if fig is None:
        return None
    try:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from PIL import Image
    except ImportError:
        return None
    try:
        FigureCanvasAgg(fig).draw()
        buffer = io.BytesIO()
        fig.savefig(buffer, format="png", dpi=144, bbox_inches="tight")
        payload = buffer.getvalue()
        if len(payload) <= max_bytes:
            return payload
        image = Image.open(io.BytesIO(payload))
        resampling = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
        for scale in (0.75, 0.5, 0.33, 0.25, 0.16, 0.1):
            candidate = image.copy()
            candidate.thumbnail(
                (
                    max(1, int(image.width * scale)),
                    max(1, int(image.height * scale)),
                ),
                resampling,
            )
            output = io.BytesIO()
            candidate.save(output, format="PNG", optimize=True)
            payload = output.getvalue()
            if len(payload) <= max_bytes:
                return payload
    except Exception:
        return None
    return None


def _clamped_timeout(timeout: Any) -> httpx.Timeout:
    with suppress(AttributeError):
        return httpx.Timeout(
            connect=_clamped_timeout_value(timeout.connect),
            read=_clamped_timeout_value(timeout.read),
            write=_clamped_timeout_value(timeout.write),
            pool=_clamped_timeout_value(timeout.pool),
        )
    return httpx.Timeout(_clamped_timeout_value(timeout))


def _clamped_timeout_value(value: Any) -> float:
    if value is None:
        return FIGURE_CAPTURE_TIMEOUT_SECONDS
    with suppress(TypeError, ValueError):
        return min(float(value), FIGURE_CAPTURE_TIMEOUT_SECONDS)
    return FIGURE_CAPTURE_TIMEOUT_SECONDS


def _session_id(session: Mapping[str, Any] | None) -> str | None:
    """The active session id, or ``None`` when no session context is set."""

    if not session or not session.get("session_id"):
        return None
    return str(session["session_id"])


def _capture_outbox_enabled() -> bool:
    return os.getenv(CAPTURE_OUTBOX_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def _queue_project_id(
    client: LabTracker | None, bound_project_id: str | None, endpoint_key: str | None
) -> str | None:
    """The project a queued capture names: the resolved one, else the default."""

    if bound_project_id:
        return str(bound_project_id)
    if client is not None:
        return client.default_project_id
    return load_connection_profile(base_url=endpoint_key).get("default_project_id")


def _unrefused_session_target(
    session: Mapping[str, Any] | None, project_id: str
) -> str | None:
    target = session_target(session, project_id)
    if target is None or (target, project_id) in _REFUSED_SESSION_TARGETS:
        return None
    return target


def _refused_session_target(
    exc: Exception, targets: Iterable[EntityRef]
) -> tuple[str, tuple[int, str, str]] | None:
    """The declared session id and the refusal when ``exc`` is the server refusing it."""

    if not isinstance(exc, LTError):
        return None
    refusal = (exc.status_code, exc.error_code, exc.error_message)
    if refusal not in SESSION_TARGET_REJECTIONS:
        return None
    session_id = next((ref.entity_id for ref in targets if ref.entity_type == "session"), None)
    if session_id is None:
        return None
    return session_id, (int(refusal[0] or 0), str(refusal[1]), str(refusal[2]))


def _upload_with_session_fallback(
    upload: Callable[[dict[str, NoteMetadataScalar], list[EntityRef]], tuple[LTRecord, int]],
    *,
    metadata: dict[str, NoteMetadataScalar],
    targets: list[EntityRef],
    project_id: str,
    kind: str,
) -> tuple[LTRecord, int, dict[str, NoteMetadataScalar]]:
    """Upload once; if the server refuses the session target, retry once without it.

    The retry keeps every other target and the session id as plain metadata
    (``capture_session_id``). The session is blamed, and remembered for the
    process, only when the retry without it is accepted.
    """

    try:
        note, status_code = upload(metadata, targets)
    except Exception as exc:
        refused = _refused_session_target(exc, targets)
        if refused is None:
            raise
        session_id, refusal = refused
        remaining = [ref for ref in targets if ref.entity_type != "session"]
        retry_metadata = dict(metadata)
        if not remaining:
            retry_metadata.pop(DECLARED_TARGET_SOURCE_KEY, None)
        note, status_code = upload(retry_metadata, remaining)
        _REFUSED_SESSION_TARGETS.add((session_id, project_id))
        _warn_once(
            f"session-target-refused:{session_id}:{project_id}",
            SESSION_TARGET_DROPPED_NOTICE.format(
                session_id=session_id,
                reason=SESSION_REFUSAL_REASONS[refusal].format(project_id=project_id),
                project_id=project_id,
                kind=kind,
            ),
        )
        return note, status_code, retry_metadata
    return note, status_code, metadata


def _warn_unbound_autotrack(path: Path, capture_project: CaptureProject | None) -> None:
    """Name each unbound checkout root (or bare save directory) once per process."""

    root = capture_checkout_root(path)
    if root is None and capture_project is None:
        folder = path.expanduser().parent.resolve()
        _warn_unbound_once(
            f"{AUTOTRACK_UNBOUND_REASON}:{folder}",
            AUTOTRACK_UNBOUND_NOTICE.format(
                checkout=folder,
                why=AUTOTRACK_OUTSIDE_CHECKOUT_WHY,
                remedy=AUTOTRACK_LOOSE_FOLDER_REMEDY,
            ),
        )
        return
    why = AUTOTRACK_WATCH_CONFIG_WHY if capture_project is not None else AUTOTRACK_NO_PROJECT_WHY
    checkout = root or path.expanduser().parent.resolve()
    _warn_unbound_once(
        f"{AUTOTRACK_UNBOUND_REASON}:{checkout}",
        AUTOTRACK_UNBOUND_NOTICE.format(
            checkout=checkout, why=why, remedy=AUTOTRACK_CHECKOUT_REMEDY
        ),
    )


def _warn_unbound_once(key: str, message: str) -> None:
    if key in _WARNED:
        return
    if _PERSISTENT_UNBOUND_NOTICES[0] and not _claim_unbound_notice(key):
        _WARNED.add(key)
        return
    _warn_once(key, message)


def _claim_unbound_notice(key: str, *, now: float | None = None) -> bool:
    """Record that ``key``'s notice is shown now; False if shown within the week."""

    base = os.getenv("LAB_TRACKER_CONFIG_DIR")
    path = (Path(base).expanduser() if base else Path.home() / ".lab-tracker") / (
        UNBOUND_NOTICE_FILENAME
    )
    current = time.time() if now is None else now
    shown: dict[str, float] = {}
    with suppress(OSError, ValueError, TypeError):
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            shown = {
                str(name): float(when)
                for name, when in loaded.items()
                if isinstance(when, (int, float))
                and current - float(when) < UNBOUND_NOTICE_REPEAT_SECONDS
            }
    if key in shown:
        return False
    shown[key] = current
    newest = sorted(shown.items(), key=lambda item: item[1])[-UNBOUND_NOTICE_MAX_ENTRIES:]
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f".{path.name}.{uuid.uuid4().hex}.partial")
        partial.write_text(json.dumps(dict(newest), sort_keys=True), encoding="utf-8")
        os.replace(partial, path)
    return True


def _queue_capture_offline(
    *,
    path: Path,
    kind: str,
    project_id: str | None,
    session: Mapping[str, Any] | None,
    client_capture_id: str,
    content_hash: str,
    metadata: Mapping[str, NoteMetadataScalar],
    reason: str,
    preview: _PreviewPayload,
    preview_max_bytes: int,
    in_memory: bool,
    revision_id: str,
    source_uri: str,
) -> Path | None:
    """Write the capture as a watch-outbox event so a later sync delivers it.

    Returns the event path, or ``None`` when queueing is disabled, no project
    is known, or the outbox cannot be written (never raises: the figure was
    already saved to disk and the caller reports a plain failure instead).
    Inline displays and generated previews have no file to verify later.
    Keep only the bytes we planned to upload in the outbox's blobs folder.
    """

    if not _capture_outbox_enabled() or not project_id:
        return None
    try:
        from lab_tracker_client import git_capture
        from lab_tracker_client import watch as watch_capture

        try:
            root = git_capture.repo_toplevel(path.parent)
        except Exception:  # noqa: BLE001 - not a repo: the checkout is the cwd.
            root = Path.cwd().resolve()
        config, _config_error = git_capture.resolve_watch_config(root)
        try:
            relative_path = path.resolve().relative_to(root).as_posix()
        except ValueError:
            relative_path = path.name
        title = path.name
        upload_hash = content_hash
        if in_memory or preview.path != path:
            upload_hash = _bytes_sha256(preview.payload)
            path = _queued_payload_file(
                config.outbox_path(), preview.payload, upload_hash, preview.path.suffix
            )
        extra = {
            str(key): value
            for key, value in metadata.items()
            if not str(key).startswith("evidence_")
            and isinstance(value, (str, bool, int, float))
        }
        event = watch_capture.make_event(
            capture_id=client_capture_id,
            event_id=f"{kind}-{content_hash[:16]}",
            capture_kind=kind,
            adapter=f"lab-tracker-client-{kind}",
            sink=watch_capture.SINK_STAGED_NOTE,
            observed_at=str(metadata["evidence_source_observed_at"]),
            source={
                "provider": f"local-{kind}",
                "uri": source_uri,
                "external_id": client_capture_id,
                "path": str(path.resolve()),
                "root": str(root),
                "root_uri": root.as_uri(),
                "relative_path": relative_path,
                "content_hash": upload_hash,
                "size_bytes": preview.size_bytes,
                "mtime": path.stat().st_mtime,
                # The session (if any) is the active context: the sync
                # verifies it against the project and labels the target
                # config_default, as it does for a watch scan.
                **watch_capture.active_session_source(session),
            },
            context={"project_id": project_id, "session_id": _session_id(session)},
            payload={
                "title": title,
                "summary": f"Queued {kind} capture while Lab Tracker was unreachable.",
                "status": "staged",
                "metadata": extra,
                "client_capture_id": client_capture_id,
                "revision_id": revision_id,
                "preview_name": preview.path.name,
                "preview_max_bytes": int(preview_max_bytes),
                "no_preview": preview.no_preview,
                "queue_reason": reason[:500],
            },
        )
        return watch_capture.write_event(event, config.outbox_path())
    except Exception as exc:  # noqa: BLE001 - queueing is best effort.
        _warn_once(
            f"queue-failed:{type(exc).__name__}",
            f"Lab Tracker could not queue the {kind} capture offline: {exc}",
        )
        return None


def sync_queued_capture(
    client: LabTracker,
    *,
    project_id: str,
    event: Mapping[str, Any],
    source_payload: bytes,
    metadata: dict[str, NoteMetadataScalar],
    targets: list[EntityRef],
) -> FigureCaptureResult:
    """Deliver only the bytes verified by watch, retaining the original's digest."""

    source, payload = event["source"], event["payload"]
    kind = str(event["capture_kind"])
    capture_id = str(payload["client_capture_id"])
    source_uri = str(source["uri"])
    title = Path(payload["title"]).name
    content_hash = str(metadata.get(f"{kind}_content_hash_current") or source["content_hash"])
    max_bytes = int(payload.get("preview_max_bytes", FIGURE_PREVIEW_MAX_BYTES))
    if payload.get("preview_name") and len(source_payload) <= max_bytes:
        name = Path(payload["preview_name"]).name
        preview = _PreviewPayload(
            path=Path(name),
            payload=source_payload,
            content_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            no_preview=bool(payload.get("no_preview")),
        )
    else:
        # Older clients queued the entire original, even above the preview limit.
        preview = _preview_payload(
            fig=None,
            path=Path(title),
            full_payload=source_payload,
            full_size_bytes=int(metadata.get(f"{kind}_full_size_bytes", len(source_payload))),
            max_bytes=max_bytes,
            source_uri=source_uri,
            content_hash=content_hash,
        )
    evidence = build_evidence_metadata(
        source_provider=str(source["provider"]),
        source_uri=source_uri,
        source_external_id=capture_id,
        content_hash=content_hash,
        capture_kind=kind,
        adapter=str(event["adapter"]),
        title=title,
        observed_at=str(event["observed_at"]),
        metadata=metadata,
    )
    result = _deliver_capture(
        client,
        project_id=project_id,
        kind=kind,
        preview=preview,
        targets=targets,
        revision_id=payload.get("revision_id") or _bounded_capture_id(
            f"{capture_id}:{content_hash[:12]}"
        ),
        result_defaults={
            "path": source["path"],
            "source_external_id": capture_id,
            "source_uri": source_uri,
            "content_hash": content_hash,
            "metadata": evidence,
            "client_capture_id": capture_id,
        },
    )
    if result.errors:
        raise LTValidationError("; ".join(result.errors))
    return result


def _queued_payload_file(outbox: Path, payload: bytes, content_hash: str, suffix: str) -> Path:
    """Keep queued in-memory capture bytes as ``<outbox>/blobs/<hash><suffix>``.

    One file per distinct content, written atomically once and never
    rewritten, so the queued event's size, hash, and mtime stay valid.
    """

    safe_suffix = suffix if suffix.startswith(".") and suffix[1:].isalnum() else ".bin"
    folder = Path(outbox) / QUEUED_PAYLOAD_DIRNAME
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{content_hash}{safe_suffix.lower()}"
    if not target.is_file():
        partial = folder / f".{target.name}.{uuid.uuid4().hex}.partial"
        partial.write_bytes(payload)
        os.replace(partial, target)
    return target


def _resolve_capture_client(
    *,
    client: LabTracker | None,
    project_id: str | None,
) -> tuple[LabTracker | None, str | None, bool]:
    if client is not None:
        resolved_project_id = project_id or client.default_project_id
        return client, str(resolved_project_id) if resolved_project_id else None, False
    profile = load_connection_profile()
    configured_base_url = (
        os.getenv("LAB_TRACKER_BASE_URL")
        or os.getenv("LAB_TRACKER_MCP_BASE_URL")
        or profile.get("base_url")
    )
    if not configured_base_url or not (
        project_id
        or os.getenv("LAB_TRACKER_PROJECT_ID")
        or profile.get("default_project_id")
    ):
        return None, None, False
    resolved_client = LabTracker.from_env(
        timeout_seconds=FIGURE_CAPTURE_TIMEOUT_SECONDS,
    )
    # from_env only applies the profile's project when the profile describes
    # the server being targeted; project ids are per-server.
    resolved_project_id = project_id or resolved_client.default_project_id
    has_credentials = bool(
        resolved_client.access_token
        or (resolved_client.username and resolved_client.password)
    )
    if not resolved_project_id or not has_credentials:
        resolved_client.close()
        return None, None, False
    resolved_client.default_project_id = str(resolved_project_id)
    return resolved_client, str(resolved_project_id), True


def _client_capture_id(
    path: Path,
    *,
    logical_id: str | None,
    content_hash: str | None,
    kind: str = "figure",
) -> str:
    if logical_id is None:
        logical_id = _project_relative_path(path)
    cleaned = "/".join(part.strip() for part in str(logical_id).replace("\\", "/").split("/"))
    cleaned = cleaned.strip("/")
    if not cleaned:
        cleaned = path.name
    base = f"{kind}:{cleaned}"
    if content_hash:
        base = f"{base}:{content_hash[:12]}"
    return _bounded_capture_id(base)


def _bounded_capture_id(base: str) -> str:
    if len(base) <= 120:
        return base
    suffix = hashlib.sha256(base.encode("utf-8")).hexdigest()[:12]
    return f"{base[:104]}:{suffix}"


def _project_relative_path(path: Path) -> str:
    resolved = path.resolve()
    with suppress(ValueError, OSError):
        return resolved.relative_to(Path.cwd().resolve()).as_posix()
    # A script may capture two siblings with the same filename. Outside
    # the working directory the resolved URI is independent of the caller.
    return resolved.as_uri()


def _capture_context_logical_id(
    path: Path,
    *,
    root: Path,
    logical_prefix: str | None,
) -> str:
    if logical_prefix is None:
        return path.as_uri()
    relative = path.relative_to(root).as_posix()
    return f"{logical_prefix.strip('/')}/{relative}" if logical_prefix else relative


def _read_capture_file(path: Path, root: Path | None) -> tuple[int, bytes | None, str]:
    """Confine context reads even if a link replaces a file after the scan."""

    handle = open_regular_file_within(root, path) if root is not None else open_regular_file(path)
    with handle:
        size = os.fstat(handle.fileno()).st_size
        if size > FIGURE_UPLOAD_MAX_BYTES:
            # Oversized artifacts need a streaming hash for the pointer note.
            digest = hashlib.sha256()
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
            return size, None, digest.hexdigest()
        payload = handle.read(size)
        if len(payload) != size or handle.read(1):
            raise LTValidationError(f"File changed during capture: {path}")
        return size, payload, _bytes_sha256(payload)


_SNAPSHOT_SKIP_DIRS = frozenset(
    {".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache"}
)


def _snapshot_files(
    root: Path,
    patterns: Iterable[str],
    *,
    recursive: bool,
) -> _FileSnapshot:
    snapshot: _FileSnapshot = {}
    for pattern in patterns:
        iterator = root.rglob(pattern) if recursive else root.glob(pattern)
        for path in iterator:
            if _SNAPSHOT_SKIP_DIRS.intersection(path.parts):
                continue
            try:
                info = path.lstat()
                # The root is already resolved. Skip links and paths that
                # traverse them, including patterns naming a linked folder.
                if stat.S_ISREG(info.st_mode) and path.resolve() == path:
                    # Copies and atomic replacements can preserve mtime.
                    snapshot[path] = (info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns)
            except (OSError, RuntimeError):
                continue
    return snapshot


def _active_run_context() -> RunContext | None:
    context = _RUN_CONTEXT.get()
    if context is None:
        return None
    if context.expired():
        _RUN_CONTEXT.set(None)
        return None
    return context


def _git_output(*args: str) -> str:
    return git_output(None, *args)


def _git_dirty_state(head: HeadCommit) -> DirtyState:
    return git_dirty_state(None, head=head)


def _credential_free_repo_remote(remote: str) -> str:
    """Return a stable remote identity without URL-carried credentials."""

    return normalize_remote(sanitize_remote_url(remote))


def _is_transport_failure(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, (httpx.ConnectError, httpx.TimeoutException)):
            return True
        current = current.__cause__ or current.__context__
    if isinstance(exc, LTAPIError):
        text = str(exc).lower()
        return "connect" in text or "timeout" in text or "timed out" in text
    return False


def _capture_endpoint_key(client: LabTracker | None) -> str | None:
    """Identify the endpoint a capture would target, before building a client.

    Uses the explicit client's base URL when one is passed, else the env base
    URL the auto-client would use. Returning it lets the breaker short-circuit a
    known-bad endpoint without constructing an env client.
    """
    if client is not None:
        base_url = getattr(client, "base_url", None)
    else:
        profile = load_connection_profile()
        base_url = (
            os.getenv("LAB_TRACKER_BASE_URL")
            or os.getenv("LAB_TRACKER_MCP_BASE_URL")
            or profile.get("base_url")
        )
    if not base_url:
        return None
    with suppress(ValueError):
        return normalize_instance_base_url(str(base_url))
    return None


def _breaker_blocks(key: str | None) -> bool:
    """Return True if the endpoint's breaker is open and not yet ready to probe."""
    if key is None:
        return False
    entry = _BREAKERS.get(key)
    if entry is None:
        return False
    # Cooldown elapsed -> allow a single half-open probe (the caller closes the
    # breaker on success or re-trips it on failure).
    return time.monotonic() < entry.open_until


def _trip_circuit(key: str | None, error: str = "") -> None:
    if key is None:
        return
    _BREAKERS[key] = _BreakerState(
        open_until=time.monotonic() + FIGURE_CIRCUIT_COOLDOWN_SECONDS,
        last_error=error,
    )


def _close_circuit(key: str | None) -> None:
    if key is not None:
        _BREAKERS.pop(key, None)


def _figure_circuit_state() -> dict[str, float]:
    """Inspectable breaker state: endpoint -> seconds until the half-open probe."""
    now = time.monotonic()
    return {key: max(0.0, state.open_until - now) for key, state in _BREAKERS.items()}


def _warn_once(key: str, message: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(message, file=sys.stderr)


def _reset_figure_capture_state_for_tests() -> None:
    _BREAKERS.clear()
    _WARNED.clear()
    _REFUSED_SESSION_TARGETS.clear()
    _CAPTURE_NOTE_IDS.clear()
    _PERSISTENT_UNBOUND_NOTICES[0] = False
    _reset_session_hints_for_tests()
    _reset_worktree_tree_cache_for_tests()
    _RUN_CONTEXT.set(None)
