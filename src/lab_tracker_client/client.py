"""HTTP client and idempotent upsert helpers for Lab Tracker consumers."""

from __future__ import annotations

import functools
import hashlib
import json
import mimetypes
import os
import platform
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

import httpx

from lab_tracker._version import UNKNOWN_VERSION
from lab_tracker.assistant_next_questions import (
    ANSWERING_CLAIM_STATUSES,
    OPEN_GOAL_STATUSES,
    OPEN_QUESTION_STATUSES,
    build_next_questions_payload,
    project_ids_for_next_question_lookup,
    project_rows_match,
)
from lab_tracker.client_release import ReleaseIdentity, installed_release
from lab_tracker.file_watch import NotRegularFileError, open_regular_file
from lab_tracker.instance_url import (
    BASE_URL_ENV,
    DEFAULT_BASE_URL,
    LEGACY_MCP_BASE_URL_ENV,
    normalize_instance_base_url,
    resolve_instance_base_url,
)
from lab_tracker.models import (
    AnalysisStatus,
    ClaimStatus,
    DatasetStatus,
    EntityType,
    GoalStatus,
    NoteMetadataScalar,
    NoteStatus,
    ProjectStatus,
    QuestionStatus,
    QuestionType,
    SessionStatus,
    SessionType,
    StoreCapability,
    StoreKind,
    normalize_scalar_metadata,
)
from lab_tracker_client.record_documents import record_document_matches
from lab_tracker_client.transport import (
    MAX_UPLOAD_BYTES,
    HttpTransport,
    UploadTooLargeError,
    page_offset_matches,
    preflight_upload_size,
)

JsonObject = dict[str, Any]
EvidenceNoteKey = tuple[str, str, str]

DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_PAGE_SIZE = 200
_LIST_IDS = {
    "projects": "project_id",
    "questions": "question_id",
    "notes": "note_id",
    "sessions": "session_id",
    "datasets": "dataset_id",
    "analyses": "analysis_id",
    "claims": "claim_id",
    "visualizations": "viz_id",
    "goals": "goal_id",
}

PROJECT_STATUS_VALUES = tuple(status.value for status in ProjectStatus)
QUESTION_TYPE_VALUES = tuple(question_type.value for question_type in QuestionType)
QUESTION_STATUS_VALUES = tuple(status.value for status in QuestionStatus)
NOTE_STATUS_VALUES = tuple(status.value for status in NoteStatus)
ENTITY_TYPE_VALUES = tuple(entity_type.value for entity_type in EntityType)
SESSION_STATUS_VALUES = tuple(status.value for status in SessionStatus)
SESSION_TYPE_VALUES = tuple(session_type.value for session_type in SessionType)
DATASET_STATUS_VALUES = tuple(status.value for status in DatasetStatus)
ANALYSIS_STATUS_VALUES = tuple(status.value for status in AnalysisStatus)
CLAIM_STATUS_VALUES = tuple(status.value for status in ClaimStatus)
GOAL_STATUS_VALUES = tuple(status.value for status in GoalStatus)
# Route segments that serve a layered Ara artifact (GET /{scope}/{id}/ara-artifact).
ARA_ARTIFACT_SCOPES = frozenset({"goals", "questions"})
STORE_KIND_VALUES = tuple(kind.value for kind in StoreKind)
STORE_CAPABILITY_VALUES = tuple(capability.value for capability in StoreCapability)

_STORE_AUTHORITY_DENIED_ERROR_CODE = "store_authority_denied"
_MAX_STORE_AUTHORITY_GRANT_ID_LENGTH = 128

# Prefer the record's own ID over its parent and optional change set.
_ID_FIELDS = (
    "question_id",
    "note_id",
    "output_id",
    "session_id",
    "dataset_id",
    "viz_id",
    "visualization_id",
    "analysis_id",
    "claim_id",
    "goal_id",
    "store_id",
    "change_set_id",
    "project_id",
)

EVIDENCE_METADATA_KEYS = (
    "evidence_source_provider",
    "evidence_source_uri",
    "evidence_source_external_id",
    "evidence_source_observed_at",
    "evidence_capture_kind",
    "evidence_content_hash",
    "evidence_adapter",
    "evidence_title",
)

CAPTURE_HOST_METADATA_KEYS = (
    "capture_host_label",
    "capture_install_id",
    "capture_platform",
    "capture_client_version",
    "capture_client_revision",
)

# How an adapter chose the question it declared as a note target: per capture
# (a flag, manifest, or watch entry) or from the tool's configured default.
# The drained note carries the same value so a reviewer -- or the batch
# drafter -- can weigh a tool-wide default below a per-capture choice.
DECLARED_TARGET_SOURCE_KEY = "declared_target_source"
DECLARED_TARGET_SOURCE_EXPLICIT = "explicit"
DECLARED_TARGET_SOURCE_CONFIG_DEFAULT = "config_default"
DECLARED_TARGET_SOURCES = (DECLARED_TARGET_SOURCE_EXPLICIT, DECLARED_TARGET_SOURCE_CONFIG_DEFAULT)


def _install_id_path() -> Path:
    base = os.getenv("LAB_TRACKER_CONFIG_DIR")
    root = Path(base).expanduser() if base else Path.home() / ".lab-tracker"
    return root / "install-id"


def connection_profile_path() -> Path:
    base = os.getenv("LAB_TRACKER_CONFIG_DIR")
    root = Path(base).expanduser() if base else Path.home() / ".lab-tracker"
    return root / "config.json"


def load_connection_profile(
    path: Path | None = None, *, base_url: str | None = None
) -> dict[str, str]:
    """Read the persisted connection profile; fail-soft to an empty mapping.

    Environment variables always win in ``from_env``; the profile only fills
    gaps so hook-, scheduler-, and GUI-launched commands work without
    per-shell env exports. A missing or malformed file must never break a
    consumer script, so every failure path returns ``{}``. When a destination
    is given, only its own profile may supply a credential or default project.
    """

    with suppress(Exception):
        payload = json.loads((path or connection_profile_path()).read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            profile = {
                str(key): value.strip()
                for key, value in payload.items()
                if isinstance(value, str) and value.strip()
            }
            if base_url:
                try:
                    saved = normalize_instance_base_url(profile.get("base_url") or DEFAULT_BASE_URL)
                except ValueError:
                    saved = None
                if saved != normalize_instance_base_url(base_url):
                    profile.pop("access_token", None)
                    profile.pop("default_project_id", None)
            return profile
    return {}


def _resolve_install_id() -> str:
    """Read or lazily create a stable per-install id; fail-soft to ""."""
    path = _install_id_path()
    with suppress(OSError):
        if path.exists():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
    new_id = uuid.uuid4().hex
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_id + "\n", encoding="utf-8")
    return new_id


def capture_host_metadata() -> dict[str, NoteMetadataScalar]:
    """Stable, fail-soft identity for the machine performing a capture or push.

    A configurable ``LAB_TRACKER_CAPTURE_HOST`` label (hostname fallback) plus a
    persisted per-install id, the OS family, and the installed client release
    (always present; ``lab_tracker._version.UNKNOWN_VERSION`` when unreadable).
    Introduced to disambiguate the cross-machine content-hash join and to record
    which computer pushed evidence. It now also has a second, deliberate use:
    the server compares each capture source's newest capture with its own
    release to name a stale client ("update lab-tracker on the machine watching
    fly_walking_data") in the daily review.

    It reaches every capture queued through ``watch.make_event`` (``lt watch``,
    ``lt run``, ``lt pipeline``, coding-agent session, notebook and git capture),
    ``hpc.make_event``, ``repo.make_event``, and figure capture (``lt capture
    file`` included, so the R package's captures record the release of the
    ``lt`` they run). A note made by hand or import (``upsert_note``,
    ``quick_capture``, ``upload_note_file``, ``lt note``, ``lt quick``,
    ``lt import-folder``) and the MATLAB package do not record it, so they
    carry no install id or client release of their own and name no stale
    client, unless a caller writes a ``capture_install_id`` into the note's
    metadata by hand.
    """

    metadata: dict[str, NoteMetadataScalar] = {}
    label = os.getenv("LAB_TRACKER_CAPTURE_HOST", "").strip()
    if not label:
        with suppress(Exception):
            label = platform.node().strip()
    if label:
        metadata["capture_host_label"] = label
    install_id = _resolve_install_id()
    if install_id:
        metadata["capture_install_id"] = install_id
    with suppress(Exception):
        system = platform.system().strip()
        if system:
            metadata["capture_platform"] = system
    release = _installed_client_release()
    # Always stamped, so a capture with an install id and no client version
    # reliably predates release reporting; an unreadable release stamps the
    # shared unknown sentinel, which the server compares as unknown.
    metadata["capture_client_version"] = release.version or UNKNOWN_VERSION
    if release.revision:
        metadata["capture_client_revision"] = release.revision
    return metadata


@functools.lru_cache(maxsize=1)
def _installed_client_release() -> ReleaseIdentity:
    # A watch scan stamps every file; the running code's release cannot change
    # mid-process, so read the distribution metadata once.
    return installed_release()


class LTError(RuntimeError):
    """Base exception for Lab Tracker client failures.

    ``status_code``, ``error_code`` and ``error_message`` are set when the
    server answered with an error envelope, and stay ``None`` for failures
    raised on the client (``error_message`` also stays ``None`` when the
    envelope carried no message).
    """

    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None


class LTAPIError(LTError):
    """Raised when the Lab Tracker API returns an error or malformed response."""


class LTConflictError(LTAPIError):
    """Raised when an idempotency key is reused with conflicting intent."""


class LTStoreAuthorityDeniedError(LTAPIError):
    """Raised when a data-store authority grant cannot authorize registration."""


class LTPermissionDeniedError(LTAPIError):
    """Raised on HTTP 403: the credential is valid but lacks permission.

    Unlike a 401, the client neither refreshes the token nor logs in again;
    the fix is project or role access, not new credentials.
    """


class LTValidationError(LTError):
    """Raised when client-side validation catches a bad request shape."""


class LTRecord(dict[str, Any]):
    """A dict-like API record with attribute access for consumer scripts."""

    @property
    def id(self) -> Any:
        for field_name in _ID_FIELDS:
            if self.get(field_name) is not None:
                return self[field_name]
        raise AttributeError("record does not include a known id field")

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


class EvidenceNoteIndex(Protocol):
    """Evidence-key -> existing note lookup used to dedupe evidence uploads.

    A plain ``dict[EvidenceNoteKey, LTRecord]`` satisfies it, as does the
    persistent :class:`~lab_tracker_client.evidence_index.CachedEvidenceNoteIndex`.
    """

    def get(self, key: EvidenceNoteKey, /) -> LTRecord | None: ...

    def __setitem__(self, key: EvidenceNoteKey, note: LTRecord, /) -> None: ...


class _ProjectEvidenceIndex(dict[EvidenceNoteKey, LTRecord]):
    def __init__(self, project_id: str) -> None:
        super().__init__()
        self.project_id = project_id


# Sentinel distinguishing "caller did not supply this field" from an explicit
# empty/None value, so get_or_create only compares fields the caller actually
# provided (and never silently discards conflicting intent).
_UNSET: Any = object()


@dataclass(frozen=True)
class GetOrCreateResult:
    """Outcome of a get_or_create_* call.

    ``action`` is ``"created"``, ``"reused"``, or ``"updated"``. The result also
    proxies the record's ``id`` / ``get`` so existing record-shaped call sites
    keep working.
    """

    action: Literal["created", "reused", "updated"]
    record: LTRecord

    @property
    def id(self) -> Any:
        return self.record.id

    def get(self, key: str, default: Any = None) -> Any:
        return self.record.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "record": self.record.to_dict()}


def _derive_capture_id(*parts: str) -> str:
    """Deterministic idempotency key for a natural key, bounded to <=120 chars."""

    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"gc:{digest[:64]}"


def _match_or_creation_key(
    records: Iterator[LTRecord], field: str, value: str, *scope: str
) -> tuple[LTRecord | None, str]:
    """A rename frees the name, but the old record still owns its retry key."""
    base = _derive_capture_id(*scope, value)
    occupied = set()
    match = None
    for record in records:
        if record.get(field) == value:
            if match is not None:
                raise LTValidationError(
                    f"Multiple {scope[0]} records match {field} {value!r}. "
                    "Select the intended record by ID."
                )
            match = record
        key = record.get("client_capture_id")
        if isinstance(key, str) and key.startswith(base):
            occupied.add(key)
    if match is not None:
        return match, base
    # Concurrent callers seeing the same records choose the same free key.
    key = base
    generation = 0
    while key in occupied:
        generation += 1
        key = f"{base}:{generation}"
    return None, key


@dataclass(frozen=True)
class EvidenceImportResult:
    """Outcome from importing one external evidence source item."""

    action: str
    path: str
    source_external_id: str
    source_uri: str
    content_hash: str
    metadata: dict[str, NoteMetadataScalar]
    note: LTRecord | None = None
    reason: str = ""
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": self.action,
            "path": self.path,
            "source_external_id": self.source_external_id,
            "source_uri": self.source_uri,
            "evidence_content_hash": self.content_hash,
            "metadata": dict(self.metadata),
        }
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
class EntityRef:
    """Reference to a Lab Tracker entity used as a note target."""

    entity_type: str
    entity_id: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "entity_type",
            _validate_enum(
                self.entity_type,
                field_name="entity_type",
                allowed_values=ENTITY_TYPE_VALUES,
            ),
        )
        object.__setattr__(self, "entity_id", str(self.entity_id).strip())
        if not self.entity_id:
            raise LTValidationError("entity_id must not be empty.")

    def to_payload(self) -> JsonObject:
        return {"entity_type": self.entity_type, "entity_id": self.entity_id}


class LabTracker:
    """Small API client for scripts that sync consumer repos with Lab Tracker."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        username: str | None = None,
        password: str | None = None,
        access_token: str | None = None,
        default_project_id: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = normalize_instance_base_url(base_url)
        self.username = username
        self.password = password
        self.default_project_id = default_project_id
        self._access_token = access_token
        self._supplied_access_token = bool(access_token)
        # Set by ``from_env`` when the token came from the saved connection
        # profile, so a rejection points at the file that holds it.
        self._access_token_profile_path: Path | None = None
        self._transport = HttpTransport(
            base_url=self.base_url,
            timeout_seconds=timeout_seconds,
            auth=self,
            transport=transport,
        )

    @property
    def _client(self) -> httpx.Client:
        # Retained for callers that read the underlying client (e.g. figure
        # capture reads its configured timeout to compute a clamped value).
        return self._transport.client

    # --- TransportAuth policy (injected into the shared HttpTransport) --------
    @property
    def surface(self) -> str:
        return "cli"

    def initial_bearer(self) -> str | None:
        return self._bearer_token(required=False)

    def refresh_bearer(self, response: httpx.Response) -> str:
        supplied_token_used = bool(self._access_token and self._supplied_access_token)
        if supplied_token_used and not self._has_login_credentials():
            if self._access_token_profile_path is not None:
                raise LTAPIError(
                    "The access token saved in the connection profile "
                    f"({self._access_token_profile_path}) was rejected by the Lab "
                    "Tracker API. Save a fresh one with 'lt setup connect "
                    "--save-token', or set LAB_TRACKER_ACCESS_TOKEN, or set "
                    "LAB_TRACKER_USERNAME and LAB_TRACKER_PASSWORD so the client "
                    "can log in."
                )
            raise LTAPIError(
                "LAB_TRACKER_ACCESS_TOKEN was rejected by the Lab Tracker API. "
                "Refresh the token or set LAB_TRACKER_USERNAME and "
                "LAB_TRACKER_PASSWORD so the client can log in."
            )
        self._access_token = None
        self._supplied_access_token = False
        return self._bearer_token(required=True)

    def wrap_transport_error(self, method: str, path: str, exc: Exception) -> Exception:
        return LTAPIError(f"Lab Tracker request {method} {path} failed: {exc}")

    @classmethod
    def from_env(cls, *, timeout_seconds: float | None = None) -> LabTracker:
        """Build a client from environment variables used by consumer repos.

        Values absent from the environment fall back to the persisted
        connection profile (``~/.lab-tracker/config.json``, written only by
        the consent-gated ``lt setup connect``); env vars always win. The
        profile's access token is used only when the environment supplies no
        credentials of its own (a token or a username) and does not point at
        a different server than the one the token was saved for.
        """

        canonical_env_url = os.getenv(BASE_URL_ENV)
        legacy_env_url = os.getenv(LEGACY_MCP_BASE_URL_ENV)
        env_base_url = None
        if canonical_env_url or legacy_env_url:
            env_base_url = resolve_instance_base_url(
                (
                    (BASE_URL_ENV, canonical_env_url),
                    (LEGACY_MCP_BASE_URL_ENV, legacy_env_url),
                )
            )
        profile = load_connection_profile(base_url=env_base_url)
        env_username = os.getenv("LAB_TRACKER_USERNAME") or os.getenv("LAB_TRACKER_MCP_USERNAME")
        profile_token = profile.get("access_token")
        profile_project_id = profile.get("default_project_id")
        try:
            profile_base_url = normalize_instance_base_url(
                profile.get("base_url") or DEFAULT_BASE_URL,
                setting_name="connection profile base_url",
            )
        except ValueError:
            profile_base_url = DEFAULT_BASE_URL
            profile_token = None
            profile_project_id = None
        if env_username:
            profile_token = None
        env_token = os.getenv("LAB_TRACKER_ACCESS_TOKEN")
        client = cls(
            base_url=env_base_url or profile_base_url,
            username=env_username,
            password=os.getenv("LAB_TRACKER_PASSWORD") or os.getenv("LAB_TRACKER_MCP_PASSWORD"),
            access_token=env_token or profile_token,
            default_project_id=os.getenv("LAB_TRACKER_PROJECT_ID") or profile_project_id,
            timeout_seconds=(
                timeout_seconds
                if timeout_seconds is not None
                else float(
                    os.getenv(
                        "LAB_TRACKER_HTTP_TIMEOUT",
                        str(DEFAULT_TIMEOUT_SECONDS),
                    )
                )
            ),
        )
        if not env_token and profile_token:
            client._access_token_profile_path = connection_profile_path()
        return client

    @property
    def access_token(self) -> str | None:
        return self._access_token

    def close(self) -> None:
        self._transport.close()

    def __enter__(self) -> LabTracker:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def health(self) -> JsonObject:
        return self._request("GET", "/health", authenticated=False)

    def readiness(self) -> JsonObject:
        return self._request("GET", "/readiness")

    def list_projects(
        self,
        *,
        status: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        resolved_status = _validate_optional_enum(
            status,
            field_name="project status",
            allowed_values=PROJECT_STATUS_VALUES,
        )
        return self._list_all(
            "/projects",
            params={"status": resolved_status},
            limit=limit,
            offset=offset,
        )

    def iter_projects(self) -> Iterator[LTRecord]:
        """Iterate every visible project without the list API's total-result cap."""
        return self._iter_all("/projects")

    def list_questions(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        question_type: str | None = None,
        search: str | None = None,
        parent_question_id: str | None = None,
        ancestor_question_id: str | None = None,
        limit: int | None = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        resolved_status = _validate_optional_enum(
            status,
            field_name="question status",
            allowed_values=QUESTION_STATUS_VALUES,
        )
        resolved_type = _validate_optional_enum(
            question_type,
            field_name="question_type",
            allowed_values=QUESTION_TYPE_VALUES,
        )
        return self._list_all(
            "/questions",
            params={
                "project_id": project_id,
                "status": resolved_status,
                "question_type": resolved_type,
                "search": search,
                "parent_question_id": parent_question_id,
                "ancestor_question_id": ancestor_question_id,
            },
            limit=limit,
            offset=offset,
        )

    def list_notes(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: str | None = None,
        until: str | None = None,
        target_entity_type: str | None = None,
        target_entity_id: str | None = None,
        limit: int | None = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        resolved_status = _validate_optional_enum(
            status,
            field_name="note status",
            allowed_values=NOTE_STATUS_VALUES,
        )
        resolved_target_type = _validate_optional_enum(
            target_entity_type,
            field_name="target_entity_type",
            allowed_values=ENTITY_TYPE_VALUES,
        )
        return self._list_all(
            "/notes",
            params={
                "project_id": project_id,
                "status": resolved_status,
                "created_by": created_by,
                "since": since,
                "until": until,
                "target_entity_type": resolved_target_type,
                "target_entity_id": target_entity_id,
            },
            limit=limit,
            offset=offset,
        )

    def get_session(self, session_id: str) -> LTRecord:
        return self._data_record(
            self._request(
                "GET", f"/sessions/{_require_non_empty(str(session_id), 'session_id')}"
            )
        )

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        session_type: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        return self._list_all(
            "/sessions",
            params={
                "project_id": project_id,
                "status": _validate_optional_enum(
                    status,
                    field_name="session status",
                    allowed_values=SESSION_STATUS_VALUES,
                ),
                "session_type": _validate_optional_enum(
                    session_type,
                    field_name="session_type",
                    allowed_values=SESSION_TYPE_VALUES,
                ),
            },
            limit=limit,
            offset=offset,
        )

    def create_data_store(
        self,
        *,
        authority_grant_id: str,
        name: str,
        kind: str,
        root: str,
        project_id: str | None = None,
        group_id: str | None = None,
        capabilities: Sequence[str] | None = None,
        endpoint: str | None = None,
        credential_ref: str | None = None,
        is_default: bool = False,
    ) -> LTRecord:
        """Register one explicitly authorized project- or group-scoped store.

        ``authority_grant_id`` names operator-owned authority; it is required
        even though the wire schema accepts omission so every server-side
        authority mismatch can remain opaque. Exactly one scope must be
        supplied. Omitting ``capabilities`` delegates kind defaults to the
        server, while an explicit sequence is validated without rewriting it.
        """

        if (project_id is None) == (group_id is None):
            raise LTValidationError("Provide exactly one of project_id or group_id.")
        resolved_scope: JsonObject
        if project_id is not None:
            resolved_scope = {
                "project_id": _require_non_empty(str(project_id), "project_id"),
                "group_id": None,
            }
        else:
            resolved_scope = {
                "project_id": None,
                "group_id": _require_non_empty(str(group_id), "group_id"),
            }

        resolved_capabilities: list[str] | None = None
        if capabilities is not None:
            if isinstance(capabilities, (str, bytes)):
                raise LTValidationError("capabilities must be a sequence of capability names.")
            resolved_capabilities = [
                _validate_enum(
                    capability,
                    field_name="store capability",
                    allowed_values=STORE_CAPABILITY_VALUES,
                )
                for capability in capabilities
            ]

        payload: JsonObject = {
            **resolved_scope,
            "authority_grant_id": _validate_store_authority_grant_id(authority_grant_id),
            "name": _require_non_empty_preserved(name, "name"),
            "kind": _validate_enum(
                kind,
                field_name="store kind",
                allowed_values=STORE_KIND_VALUES,
            ),
            "root": _require_non_empty_preserved(root, "root"),
            "capabilities": resolved_capabilities,
            "endpoint": endpoint,
            "credential_ref": credential_ref,
            "is_default": is_default,
        }
        return self._data_record(
            self._request(
                "POST",
                "/data-stores",
                json_payload=payload,
            )
        )

    def register_acquisition_output(
        self,
        session_id: str,
        *,
        file_path: str,
        checksum: str,
        size_bytes: int | None = None,
    ) -> LTRecord:
        payload: JsonObject = {
            "file_path": _require_non_empty(file_path, "file_path"),
            "checksum": _require_non_empty(checksum, "checksum"),
        }
        if size_bytes is not None:
            if size_bytes < 0:
                raise LTValidationError("size_bytes must be 0 or greater.")
            payload["size_bytes"] = size_bytes
        return self._data_record(
            self._request(
                "POST",
                f"/sessions/{_require_non_empty(str(session_id), 'session_id')}/outputs",
                json_payload=payload,
            )
        )

    def list_datasets(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        return self._list_all(
            "/datasets",
            params={
                "project_id": project_id,
                "status": _validate_optional_enum(
                    status,
                    field_name="dataset status",
                    allowed_values=DATASET_STATUS_VALUES,
                ),
                "created_by": created_by,
                "since": since,
                "until": until,
            },
            limit=limit,
            offset=offset,
        )

    def list_analyses(
        self,
        *,
        project_id: str | None = None,
        dataset_id: str | None = None,
        question_id: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        return self._list_all(
            "/analyses",
            params={
                "project_id": project_id,
                "dataset_id": dataset_id,
                "question_id": question_id,
                "status": _validate_optional_enum(
                    status,
                    field_name="analysis status",
                    allowed_values=ANALYSIS_STATUS_VALUES,
                ),
                "created_by": created_by,
                "since": since,
                "until": until,
            },
            limit=limit,
            offset=offset,
        )

    def list_claims(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        dataset_id: str | None = None,
        analysis_id: str | None = None,
        created_by: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        return self._list_all(
            "/claims",
            params={
                "project_id": project_id,
                "status": _validate_optional_enum(
                    status,
                    field_name="claim status",
                    allowed_values=CLAIM_STATUS_VALUES,
                ),
                "dataset_id": dataset_id,
                "analysis_id": analysis_id,
                "created_by": created_by,
                "since": since,
                "until": until,
            },
            limit=limit,
            offset=offset,
        )

    def list_visualizations(
        self,
        *,
        project_id: str | None = None,
        analysis_id: str | None = None,
        claim_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        return self._list_all(
            "/visualizations",
            params={
                "project_id": project_id,
                "analysis_id": analysis_id,
                "claim_id": claim_id,
                "since": since,
                "until": until,
            },
            limit=limit,
            offset=offset,
        )

    def provenance(self, entity_type: str, entity_id: str) -> JsonObject:
        """Fetch the PROV-O/JSON-LD provenance document for one record.

        ``entity_type`` is the plural route segment: ``datasets``, ``analyses``,
        or ``claims``. The returned document is self-contained JSON-LD, readable
        without a running Lab Tracker instance once written to disk.
        """

        allowed = {"datasets", "analyses", "claims"}
        if entity_type not in allowed:
            raise LTValidationError(
                f"provenance entity_type must be one of {sorted(allowed)}; got {entity_type!r}."
            )
        document = self._request("GET", f"/{entity_type}/{entity_id}/provenance")
        if not record_document_matches(document, entity_type, entity_id):
            raise LTAPIError("Could not confirm the requested provenance record. Retry the export.")
        return document

    def ara_artifact(
        self,
        scope: str,
        entity_id: str,
        *,
        layer: str | None = None,
    ) -> JsonObject:
        """Fetch the layered Ara JSON-LD artifact for one goal or root question.

        ``scope`` is the plural route segment: ``goals`` or ``questions``. The
        full artifact embeds every layer; ``layer`` narrows it to one of
        ``logic``, ``src``, ``trace``, or ``evidence``. The document is raw
        JSON-LD (no envelope), readable without a running instance.
        """

        if scope not in ARA_ARTIFACT_SCOPES:
            raise LTValidationError(
                f"ara_artifact scope must be one of {sorted(ARA_ARTIFACT_SCOPES)}; got {scope!r}."
            )
        entity_id = _require_non_empty(entity_id, field_name="entity_id")
        path = f"/{scope}/{entity_id}/ara-artifact"
        if layer is not None:
            path = f"{path}/{layer}"
        document = self._request("GET", path)
        if not record_document_matches(document, scope, entity_id, layer):
            raise LTAPIError("Could not confirm the requested artifact or layer. Retry the export.")
        return document

    def list_goals(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        status = _validate_optional_enum(
            status, field_name="goal status", allowed_values=GOAL_STATUS_VALUES
        )
        return list(self._iter_goals(project_id, status=status, limit=limit, offset=offset))

    def _iter_goals(
        self,
        project_id: str | None,
        *,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> Iterator[LTRecord]:
        path = "/goals" if project_id is None else f"/projects/{project_id}/goals"
        return self._iter_all(
            path, params={"status": status}, offset=offset, limit=limit, goal_project_id=project_id
        )

    def next_questions(
        self,
        *,
        project_id: str | None = None,
        limit: int = 5,
    ) -> JsonObject:
        # The requested limit applies after ranking, across every page.
        goals: list[JsonObject] = []
        for status in OPEN_GOAL_STATUSES:
            goals.extend(self._iter_goals(project_id, status=status))
        if not goals:
            return build_next_questions_payload([], [], [], limit=limit)

        project_ids = project_ids_for_next_question_lookup(goals, project_id)
        questions: list[JsonObject] = []
        claims: list[JsonObject] = []
        for lookup_project_id in project_ids:
            for status in OPEN_QUESTION_STATUSES:
                questions.extend(
                    self._iter_all(
                        "/questions", params={"project_id": lookup_project_id, "status": status}
                    )
                )
            for status in ANSWERING_CLAIM_STATUSES:
                claims.extend(
                    self._iter_all(
                        "/claims", params={"project_id": lookup_project_id, "status": status}
                    )
                )

        return build_next_questions_payload(goals, questions, claims, limit=limit)

    def find_project_by_name(self, name: str) -> LTRecord | None:
        cleaned = _require_non_empty(name, "name")
        for project in self._iter_all("/projects"):
            if project.get("name") == cleaned:
                return project
        return None

    def get_or_create_project(
        self,
        *,
        name: str,
        description: str | Any = _UNSET,
        status: str | None | Any = _UNSET,
        on_conflict: str = "error",
    ) -> GetOrCreateResult:
        """Find or create a project by name, honestly and atomically.

        Returns a :class:`GetOrCreateResult` whose ``action`` distinguishes
        ``created`` / ``reused`` / ``updated``. Only caller-supplied fields are
        compared against an existing project; a divergence raises
        ``LTValidationError`` (never a silent discard) unless
        ``on_conflict="update"`` is passed, which PATCHes the record instead.

        On create a deterministic ``client_capture_id`` derived from the name is
        sent, so concurrent identical calls resolve to one canonical project
        server-side rather than duplicating a graph node.
        """

        cleaned_name = _require_non_empty(name, "name")
        resolved_status = (
            _validate_optional_enum(
                status,
                field_name="project status",
                allowed_values=PROJECT_STATUS_VALUES,
            )
            if status is not _UNSET
            else _UNSET
        )
        existing, capture_id = _match_or_creation_key(
            self.iter_projects(), "name", cleaned_name, "project"
        )
        if existing is not None:
            conflicts = _project_field_conflicts(
                existing, description=description, status=resolved_status
            )
            if conflicts:
                if on_conflict == "update":
                    return GetOrCreateResult(
                        "updated",
                        self._patch_project(
                            existing.id, description=description, status=resolved_status
                        ),
                    )
                raise LTValidationError(
                    f"Existing project {cleaned_name!r} differs from the supplied "
                    f"fields ({_format_conflicts(conflicts)}). Pass on_conflict="
                    "'update' to apply the change, or reconcile the inputs."
                )
            return GetOrCreateResult("reused", existing)
        payload, status_code = self._request_with_status(
            "POST",
            "/projects",
            json_payload={
                "name": cleaned_name,
                "description": "" if description is _UNSET else description,
                "status": None if resolved_status is _UNSET else resolved_status,
                "client_capture_id": capture_id,
            },
        )
        record = self._data_record(payload)
        return GetOrCreateResult("created" if status_code == 201 else "reused", record)

    def _patch_project(
        self, project_id: Any, *, description: str | Any, status: str | None | Any
    ) -> LTRecord:
        payload: JsonObject = {}
        if description is not _UNSET:
            payload["description"] = description
        if status is not _UNSET and status is not None:
            payload["status"] = status
        return self._data_record(
            self._request(
                "PATCH",
                f"/projects/{_require_non_empty(str(project_id), 'project_id')}",
                json_payload=payload,
            )
        )

    def upsert_project(
        self,
        *,
        name: str,
        description: str = "",
        status: str | None = None,
    ) -> LTRecord:
        """Deprecated: use :meth:`get_or_create_project`.

        Preserves the record-returning contract. Fields are compared only when
        supplied (a non-empty description or an explicit status), so an existing
        project is reused when they match and a conflict is raised when they do
        not — the honesty fix. A bare ``upsert_project(name=...)`` still reuses.
        """

        return self.get_or_create_project(
            name=name,
            description=description if description != "" else _UNSET,
            status=status if status is not None else _UNSET,
        ).record

    def find_question_by_text(self, project_id: str, text: str) -> LTRecord | None:
        cleaned = _require_non_empty(text, "text")
        for question in self._iter_all("/questions", params={"project_id": str(project_id)}):
            if question.get("text") == cleaned:
                return question
        return None

    def get_or_create_question(
        self,
        *,
        project_id: str,
        text: str,
        question_type: str | Any = _UNSET,
        status: str | None | Any = _UNSET,
        hypothesis: str | None | Any = _UNSET,
        parent_question_ids: Sequence[str] | None | Any = _UNSET,
        on_conflict: str = "error",
    ) -> GetOrCreateResult:
        """Find or create a question by text, honestly and atomically.

        Returns a :class:`GetOrCreateResult` (``created`` / ``reused`` /
        ``updated``). Only caller-supplied fields are compared against an
        existing question; a divergence raises ``LTValidationError`` unless
        ``on_conflict="update"``. When ``status`` is omitted the record inherits
        the server's canonical staged default (``QuestionStatus.STAGED``);
        promote deliberately with :meth:`activate_question`. On create a
        deterministic ``client_capture_id`` derived from (project, text) is sent
        so concurrent identical calls resolve to one canonical question.
        """

        cleaned_text = _require_non_empty(text, "text")
        resolved_type = (
            _validate_enum(
                question_type,
                field_name="question_type",
                allowed_values=QUESTION_TYPE_VALUES,
            )
            if question_type is not _UNSET
            else _UNSET
        )
        resolved_status = (
            _validate_optional_enum(
                status,
                field_name="question status",
                allowed_values=QUESTION_STATUS_VALUES,
            )
            if status is not _UNSET
            else _UNSET
        )
        existing, capture_id = _match_or_creation_key(
            self._iter_all("/questions", params={"project_id": str(project_id)}),
            "text",
            cleaned_text,
            "question",
            str(project_id),
        )
        if existing is not None:
            conflicts = _question_field_conflicts(
                existing,
                question_type=resolved_type,
                status=resolved_status,
                hypothesis=hypothesis,
                parent_question_ids=parent_question_ids,
            )
            if conflicts:
                if on_conflict == "update":
                    return GetOrCreateResult(
                        "updated",
                        self._data_record(
                            self._request(
                                "PATCH",
                                f"/questions/{existing.id}",
                                json_payload={name: pair[1] for name, pair in conflicts.items()},
                                preserve_json_nulls=True,
                            )
                        ),
                    )
                raise LTValidationError(
                    f"Existing question {cleaned_text!r} differs from the supplied "
                    f"fields ({_format_conflicts(conflicts)}). Pass on_conflict="
                    "'update' to apply the change, or reconcile the inputs."
                )
            return GetOrCreateResult("reused", existing)
        payload, status_code = self._request_with_status(
            "POST",
            "/questions",
            json_payload={
                "project_id": str(project_id),
                "text": cleaned_text,
                "question_type": (
                    QuestionType.OTHER.value if resolved_type is _UNSET else resolved_type
                ),
                "hypothesis": None if hypothesis is _UNSET else hypothesis,
                "status": None if resolved_status is _UNSET else resolved_status,
                "parent_question_ids": (
                    [] if parent_question_ids is _UNSET else list(parent_question_ids or [])
                ),
                "client_capture_id": capture_id,
            },
        )
        record = self._data_record(payload)
        return GetOrCreateResult("created" if status_code == 201 else "reused", record)

    def upsert_question(
        self,
        *,
        project_id: str,
        text: str,
        question_type: str = QuestionType.OTHER.value,
        status: str | None = None,
        hypothesis: str | None = None,
        parent_question_ids: Sequence[str] | None = None,
    ) -> LTRecord:
        """Deprecated: use :meth:`get_or_create_question`.

        Preserves the record-returning contract. Fields are compared only when
        supplied (an explicit non-default question_type/status/hypothesis/
        parents), so a matching existing question is reused and a conflicting one
        raises — the honesty fix. When ``status`` is omitted the record stages.
        """

        return self.get_or_create_question(
            project_id=project_id,
            text=text,
            question_type=(
                question_type if question_type != QuestionType.OTHER.value else _UNSET
            ),
            status=status if status is not None else _UNSET,
            hypothesis=hypothesis if hypothesis is not None else _UNSET,
            parent_question_ids=(
                parent_question_ids if parent_question_ids is not None else _UNSET
            ),
        ).record

    def activate_question(self, question_id: str) -> LTRecord:
        """Promote a staged question to active.

        This crosses the human review gate deliberately; it is a named,
        one-way promotion (the server rejects active -> staged). Consumers and
        agents must call it explicitly rather than relying on a create default.
        """
        return self._data_record(
            self._request(
                "PATCH",
                f"/questions/{_require_non_empty(str(question_id), 'question_id')}",
                json_payload={"status": QuestionStatus.ACTIVE.value},
            )
        )

    def find_note_by_marker(self, project_id: str, marker: str) -> LTRecord | None:
        cleaned = _require_non_empty(marker, "marker")
        match = None
        for note in self._iter_all("/notes", params={"project_id": str(project_id)}):
            if first_line_marker(str(note.get("raw_content") or "")) == cleaned:
                if match is not None:
                    raise LTConflictError(
                        "Multiple notes share this first-line marker. "
                        "Choose the intended note by ID before editing or committing it."
                    )
                match = note
        return match

    def find_evidence_note(
        self,
        *,
        project_id: str,
        source_provider: str,
        source_external_id: str,
        content_hash: str,
    ) -> LTRecord | None:
        provider = _require_non_empty(source_provider, "source_provider")
        external_id = _require_non_empty_preserved(
            source_external_id,
            "source_external_id",
        )
        digest = _require_non_empty(content_hash, "content_hash")
        evidence_key = (provider, external_id, digest)
        for note in self._iter_all("/notes", params={"project_id": str(project_id)}):
            if _evidence_note_key(note) == evidence_key:
                return note
        return None

    def build_evidence_note_index(
        self,
        *,
        project_id: str,
        cache_dir: str | Path | None = None,
    ) -> EvidenceNoteIndex:
        """Index the project's evidence notes by evidence key.

        Without ``cache_dir`` this lists every note in the project. Outbox
        syncs pass their cache directory instead, so repeated syncs refresh a
        persistent index incrementally (see
        :mod:`lab_tracker_client.evidence_index`) rather than re-listing every
        note on each run.
        """

        if cache_dir is not None:
            from lab_tracker_client.evidence_index import CachedEvidenceNoteIndex

            return CachedEvidenceNoteIndex.load(self, project_id=project_id, cache_dir=cache_dir)
        index = _ProjectEvidenceIndex(str(project_id))
        for note in self._iter_all("/notes", params={"project_id": str(project_id)}):
            key = _evidence_note_key(note)
            if key is not None:
                index.setdefault(key, note)
        return index

    def upsert_note(
        self,
        *,
        project_id: str,
        content: str,
        targets: Sequence[EntityRef | Mapping[str, Any] | tuple[str, str] | str] = (),
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        status: str | None = None,
        transcribed_text: str | None = None,
    ) -> LTRecord:
        """Find or create a note by its first-line marker.

        On a matching staged note, add supplied targets and merge metadata.
        Omitted fields stay unchanged. Reviewed notes require an explicit edit.

        When ``status`` is omitted the record inherits the server's canonical
        staged default (``NoteStatus.STAGED``); consumers and agents must not
        commit implicitly. Commit deliberately with :meth:`commit_note`.
        """
        marker = first_line_marker(content)
        if not marker:
            raise LTValidationError(
                "Note content has no first non-blank line; cannot derive idempotency marker."
            )
        resolved_status = _validate_optional_enum(
            status,
            field_name="note status",
            allowed_values=NOTE_STATUS_VALUES,
        )
        resolved_targets = [_normalize_entity_ref(target) for target in targets]
        resolved_metadata = _validate_metadata(metadata)
        existing = self.find_note_by_marker(project_id, marker)
        if existing is not None:
            existing_content = str(existing.get("raw_content") or "")
            if _canonical_note_content(existing_content) != _canonical_note_content(content):
                raise LTValidationError(
                    "Existing note with the same first-line marker has different "
                    "content. Use a unique marker or update the existing note "
                    f"explicitly. Marker: {marker!r}."
                )
            patch: JsonObject = {}
            prior_targets = existing.get("targets") or []
            additions = [target for target in resolved_targets if target not in prior_targets]
            if additions:
                patch["targets"] = [*prior_targets, *additions]
            if resolved_metadata:
                try:
                    updates = normalize_scalar_metadata(
                        resolved_metadata, preserve_evidence_id=True
                    )
                except ValueError as exc:
                    raise LTValidationError(str(exc)) from exc
                prior = existing.get("metadata") or {}
                if any(prior.get(key) != value for key, value in updates.items()):
                    patch["metadata"] = {**prior, **updates}
            if (
                transcribed_text is not None
                and transcribed_text.strip() != (existing.get("transcribed_text") or "")
            ):
                patch["transcribed_text"] = transcribed_text
            if resolved_status and resolved_status != existing.get("status"):
                patch["status"] = resolved_status
            if not patch:
                return existing
            if existing.get("status") != NoteStatus.STAGED.value:
                raise LTConflictError(
                    "A reviewed note already uses this marker. Edit that note explicitly "
                    "or use a new marker."
                )
            return self._data_record(
                self._request("PATCH", f"/notes/{existing.id}", json_payload=patch)
            )
        return self._data_record(
            self._request(
                "POST",
                "/notes",
                json_payload={
                    "project_id": str(project_id),
                    "raw_content": content,
                    "transcribed_text": transcribed_text,
                    "targets": resolved_targets,
                    "metadata": resolved_metadata,
                    "status": resolved_status,
                },
            )
        )

    def quick_capture(
        self,
        text: str | bytes,
        *,
        project_id: str | None = None,
        filename: str = "quick-capture.txt",
        content_type: str = "text/plain",
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        source: str | None = None,
        client_capture_id: str | None = None,
    ) -> LTRecord:
        resolved_project_id = project_id or self.default_project_id
        if not resolved_project_id:
            raise LTValidationError(
                "project_id is required for quick_capture, or set LAB_TRACKER_PROJECT_ID."
            )
        body = text if isinstance(text, bytes) else text.encode("utf-8")
        if not body:
            raise LTValidationError("quick_capture text must not be empty.")
        resolved_metadata = dict(_validate_metadata(metadata) or {})
        if source:
            resolved_metadata["source"] = source
        data: dict[str, str] = {"project_id": str(resolved_project_id)}
        if client_capture_id:
            data["client_capture_id"] = _require_non_empty(
                client_capture_id,
                "client_capture_id",
            )
        if resolved_metadata:
            data["metadata"] = json.dumps(resolved_metadata)
        return self._data_record(
            self._request(
                "POST",
                "/notes/quick-capture",
                data=data,
                files={"file": (_require_non_empty(filename, "filename"), body, content_type)},
            )
        )

    def _preflight_upload(self, path: Path) -> int:
        """Reject an empty or oversize file before any bytes are transferred."""

        try:
            return preflight_upload_size(path, max_bytes=MAX_UPLOAD_BYTES)
        except UploadTooLargeError as exc:
            raise LTValidationError(str(exc)) from exc

    def upload_note_file(
        self,
        *,
        project_id: str,
        file_path: str | Path,
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        status: str = NoteStatus.STAGED.value,
        content_type: str | None = None,
        transcribed_text: str | None = None,
        client_capture_id: str | None = None,
    ) -> LTRecord:
        path = Path(file_path).expanduser()
        self._preflight_upload(path)
        resolved_status = _validate_enum(
            status,
            field_name="note status",
            allowed_values=NOTE_STATUS_VALUES,
        )
        resolved_metadata = _validate_metadata(metadata)
        resolved_content_type = (
            content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        data: dict[str, str] = {
            "project_id": _require_non_empty(str(project_id), "project_id"),
            "status": resolved_status,
        }
        if client_capture_id:
            data["client_capture_id"] = _require_non_empty(client_capture_id, "client_capture_id")
        if resolved_metadata:
            data["metadata"] = json.dumps(resolved_metadata, sort_keys=True)
        if transcribed_text:
            data["transcribed_text"] = transcribed_text
        # Stream the file handle so a large upload never materializes in memory;
        # open_file re-opens per attempt so a 401 retry replays cleanly.
        response = self._transport.upload(
            "POST",
            "/notes/upload-file",
            field_name="file",
            open_file=lambda: path.open("rb"),
            filename=path.name,
            content_type=resolved_content_type,
            data=data,
        )
        if response.status_code == 422:
            raise _response_exception(LTValidationError, response)
        if response.status_code == 409:
            raise _response_exception(LTConflictError, response)
        if response.status_code == 403:
            raise _response_exception(LTPermissionDeniedError, response)
        if response.status_code >= 400:
            raise _response_exception(LTAPIError, response)
        _require_completed_response("POST", response)
        return self._data_record(_response_json(response))

    def _upload_note_file_payload(
        self,
        *,
        project_id: str,
        path: Path,
        payload: bytes,
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        status: str = NoteStatus.STAGED.value,
        content_type: str | None = None,
        transcribed_text: str | None = None,
        client_capture_id: str | None = None,
        targets: Sequence[EntityRef | Mapping[str, Any] | tuple[str, str] | str] = (),
        timeout: Any = None,
    ) -> LTRecord:
        note, _status_code = self._upload_note_file_payload_with_status(
            project_id=project_id,
            path=path,
            payload=payload,
            metadata=metadata,
            status=status,
            content_type=content_type,
            transcribed_text=transcribed_text,
            client_capture_id=client_capture_id,
            targets=targets,
            timeout=timeout,
        )
        return note

    def _upload_note_file_payload_with_status(
        self,
        *,
        project_id: str,
        path: Path,
        payload: bytes,
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        status: str = NoteStatus.STAGED.value,
        content_type: str | None = None,
        transcribed_text: str | None = None,
        client_capture_id: str | None = None,
        targets: Sequence[EntityRef | Mapping[str, Any] | tuple[str, str] | str] = (),
        timeout: Any = None,
    ) -> tuple[LTRecord, int]:
        if not payload:
            raise LTValidationError("file_path must point to a non-empty file.")
        resolved_targets = [_normalize_entity_ref(target) for target in targets]
        resolved_status = _validate_enum(
            status,
            field_name="note status",
            allowed_values=NOTE_STATUS_VALUES,
        )
        resolved_metadata = _validate_metadata(metadata)
        resolved_content_type = (
            content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        data: dict[str, str] = {
            "project_id": _require_non_empty(str(project_id), "project_id"),
            "status": resolved_status,
        }
        if client_capture_id:
            data["client_capture_id"] = _require_non_empty(
                client_capture_id,
                "client_capture_id",
            )
        if resolved_metadata:
            data["metadata"] = json.dumps(resolved_metadata, sort_keys=True)
        if transcribed_text:
            data["transcribed_text"] = transcribed_text
        if resolved_targets:
            data["targets"] = json.dumps(resolved_targets, sort_keys=True)
        response_payload, status_code = self._request_with_status(
            "POST",
            "/notes/upload-file",
            data=data,
            files={"file": (path.name, payload, resolved_content_type)},
            timeout=timeout,
        )
        return self._data_record(response_payload), status_code

    def _patch_note_metadata(
        self,
        note_id: str,
        metadata: Mapping[str, NoteMetadataScalar],
        *,
        status: str | None = None,
        timeout: Any = None,
    ) -> LTRecord:
        payload: JsonObject = {"metadata": _validate_metadata(metadata) or {}}
        if status is not None:
            payload["status"] = _validate_enum(
                status,
                field_name="note status",
                allowed_values=NOTE_STATUS_VALUES,
            )
        return self._data_record(
            self._request(
                "PATCH",
                f"/notes/{_require_non_empty(str(note_id), 'note_id')}",
                json_payload=payload,
                timeout=timeout,
            )
        )

    def commit_note(self, note_id: str) -> LTRecord:
        """Commit a staged note.

        This crosses the human review gate deliberately. Consumers and agents
        must call it explicitly rather than relying on a create default.
        """
        return self._data_record(
            self._request(
                "PATCH",
                f"/notes/{_require_non_empty(str(note_id), 'note_id')}",
                json_payload={"status": NoteStatus.COMMITTED.value},
            )
        )

    def create_analysis_graph_draft(self, note_id: str) -> LTRecord:
        """Request a human-reviewed analysis graph draft from an evidence note."""

        return self._data_record(
            self._request(
                "POST",
                f"/notes/{_require_non_empty(str(note_id), 'note_id')}/analysis-graph-drafts",
            )
        )

    def import_evidence_file(
        self,
        *,
        project_id: str,
        file_path: str | Path,
        source_provider: str = "local-folder",
        source_external_id: str | None = None,
        source_uri: str | None = None,
        adapter: str = "lt-import-folder",
        title: str | None = None,
        metadata: Mapping[str, NoteMetadataScalar] | None = None,
        status: str = NoteStatus.STAGED.value,
        content_type: str | None = None,
        dry_run: bool = False,
        evidence_note_index: EvidenceNoteIndex | None = None,
        targets: Sequence[EntityRef | Mapping[str, Any] | tuple[str, str] | str] = (),
        observed_at: str | datetime | None = None,
        client_capture_id: str | None = None,
        payload: bytes | None = None,
    ) -> EvidenceImportResult:
        """Stage one local file as an evidence note, skipping known content.

        ``payload`` is the file's bytes when the caller has already read and
        checked them (the watch sync verifies them against the scanned hash);
        ``file_path`` is then not opened again and only names the evidence.
        """

        path = Path(file_path).expanduser()
        # Supplied bytes are not re-read, so their path only names them and is
        # not resolved again (a symlink swapped in later must not rename them).
        path = path.resolve() if payload is None else path.absolute()
        if payload is None:
            if not path.is_file():
                raise LTValidationError(f"Evidence path is not a file: {path}")
            # Reject an oversize file before reading it into memory. The bytes
            # are then read exactly once: the same snapshot is hashed and
            # uploaded, so a concurrent write between the read and the upload
            # cannot desync the content hash from the transferred bytes.
            self._preflight_upload(path)
            payload = _read_non_empty_file(
                path,
                empty_message="Evidence file must not be empty.",
            )
        elif not payload:
            raise LTValidationError("Evidence file must not be empty.")
        content_hash = _bytes_sha256(payload)
        resolved_source_uri = source_uri or path.as_uri()
        resolved_external_id = source_external_id or resolved_source_uri
        evidence_metadata = build_evidence_metadata(
            source_provider=source_provider,
            source_uri=resolved_source_uri,
            source_external_id=resolved_external_id,
            content_hash=content_hash,
            capture_kind="file",
            adapter=adapter,
            title=title or path.name,
            observed_at=observed_at,
            metadata=metadata,
        )
        evidence_key = (
            str(evidence_metadata["evidence_source_provider"]),
            str(evidence_metadata["evidence_source_external_id"]),
            str(evidence_metadata["evidence_content_hash"]),
        )
        # An index only covers the project that supplied it. On a mismatch
        # neither trust a hit nor add the new project's note to the old index.
        if getattr(evidence_note_index, "project_id", str(project_id)) != str(project_id):
            evidence_note_index = None
        existing = (
            evidence_note_index.get(evidence_key) if evidence_note_index is not None else None
        )
        if existing is not None and str(existing.get("project_id", project_id)) != str(project_id):
            evidence_note_index = None
        if evidence_note_index is None:
            existing = self.find_evidence_note(
                project_id=project_id,
                source_provider=evidence_key[0],
                source_external_id=evidence_key[1],
                content_hash=evidence_key[2],
            )
        if existing is not None:
            return EvidenceImportResult(
                action="skipped",
                path=str(path),
                source_external_id=resolved_external_id,
                source_uri=resolved_source_uri,
                content_hash=content_hash,
                metadata=evidence_metadata,
                note=existing,
                reason="duplicate",
            )
        if dry_run:
            return EvidenceImportResult(
                action="skipped",
                path=str(path),
                source_external_id=resolved_external_id,
                source_uri=resolved_source_uri,
                content_hash=content_hash,
                metadata=evidence_metadata,
                reason="dry_run",
            )
        note = self._upload_note_file_payload(
            project_id=project_id,
            path=path,
            payload=payload,
            metadata=evidence_metadata,
            status=status,
            content_type=content_type,
            client_capture_id=client_capture_id,
            targets=targets,
        )
        if evidence_note_index is not None:
            evidence_note_index[evidence_key] = note
        return EvidenceImportResult(
            action="imported",
            path=str(path),
            source_external_id=resolved_external_id,
            source_uri=resolved_source_uri,
            content_hash=content_hash,
            metadata=evidence_metadata,
            note=note,
        )

    def _iter_all(
        self,
        path: str,
        *,
        params: JsonObject | None = None,
        offset: int = 0,
        limit: int | None = None,
        goal_project_id: str | None = None,
    ) -> Iterator[LTRecord]:
        # A goal's project is in the URL. Other lists use a query filter.
        filters = params or {}
        project_id = filters.get("project_id", goal_project_id)
        remaining = _validate_limit(limit) if limit is not None else None
        current_offset = _validate_offset(offset)
        id_field = _LIST_IDS[path.rsplit("/", 1)[-1]]
        seen: set[str] = set()
        total = None
        while remaining is None or remaining > 0:
            page_size = remaining if remaining is not None else MAX_PAGE_SIZE
            payload = self._request(
                "GET", path, params={**filters, "limit": page_size, "offset": current_offset}
            )
            data = payload.get("data")
            if not isinstance(data, list):
                raise LTAPIError(f"{path} response did not include a list data field.")
            # Check the entire page before a lookup can reuse a record, edit it
            # or write a sidecar based on a stale project selection.
            rows = [_record(item) for item in data]
            if not project_rows_match(project_id, rows, shared_goals=goal_project_id is not None):
                raise LTAPIError("The response belongs to a different project.")
            if not page_offset_matches(payload, current_offset):
                raise LTAPIError("Received the wrong page. Retry the request.")
            total = _page_total(payload, current_offset, len(rows), total)
            if not rows:
                break
            # A concurrent insert can shift the same record onto two pages
            # even when their offsets and totals appear consistent.
            for row in rows:
                identity = row.get(id_field)
                if isinstance(identity, str):
                    if identity.lower() in seen:
                        raise LTAPIError("A record appeared twice. Retry the request.")
                    seen.add(identity.lower())
            yield from rows if remaining is None else rows[:remaining]
            current_offset += len(rows)
            if remaining is not None:
                remaining -= len(rows)
            if total is not None:
                if current_offset >= total:
                    break
            elif remaining is not None or len(rows) < page_size:
                break

    def _list_all(
        self,
        path: str,
        *,
        params: JsonObject | None = None,
        limit: int | None = MAX_PAGE_SIZE,
        offset: int = 0,
    ) -> list[LTRecord]:
        return list(self._iter_all(path, params=params, limit=limit, offset=offset))

    def _request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        params: JsonObject | None = None,
        json_payload: JsonObject | None = None,
        data: Mapping[str, str] | None = None,
        files: dict[str, Any] | None = None,
        retry_on_unauthorized: bool = True,
        preserve_json_nulls: bool = False,
        timeout: Any = None,
    ) -> JsonObject:
        payload, _status_code = self._request_with_status(
            method,
            path,
            authenticated=authenticated,
            params=params,
            json_payload=json_payload,
            data=data,
            files=files,
            retry_on_unauthorized=retry_on_unauthorized,
            preserve_json_nulls=preserve_json_nulls,
            timeout=timeout,
        )
        return payload

    def _request_with_status(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        params: JsonObject | None = None,
        json_payload: JsonObject | None = None,
        data: Mapping[str, str] | None = None,
        files: dict[str, Any] | None = None,
        retry_on_unauthorized: bool = True,
        preserve_json_nulls: bool = False,
        timeout: Any = None,
    ) -> tuple[JsonObject, int]:
        response = self._transport.request(
            method,
            path,
            authenticated=authenticated,
            params=params,
            json=json_payload,
            data=data,
            files=files,
            retry_on_unauthorized=retry_on_unauthorized,
            preserve_json_nulls=preserve_json_nulls,
            timeout=timeout,
        )
        if response.status_code == 422:
            raise _response_exception(LTValidationError, response)
        if response.status_code == 409:
            raise _response_exception(LTConflictError, response)
        if (
            response.status_code == 403
            and _response_error_field(response, "code") == _STORE_AUTHORITY_DENIED_ERROR_CODE
        ):
            raise _response_exception(LTStoreAuthorityDeniedError, response)
        if response.status_code == 403:
            raise _response_exception(LTPermissionDeniedError, response)
        if response.status_code >= 400:
            raise _response_exception(LTAPIError, response)
        _require_completed_response(method, response)
        return _response_json(response), response.status_code

    def _has_login_credentials(self) -> bool:
        return bool((self.username or "").strip() and self.password)

    def _bearer_token(self, *, required: bool) -> str | None:
        if self._access_token:
            return self._access_token
        username = (self.username or "").strip()
        password = self.password or ""
        if not username or not password:
            if required:
                raise LTAPIError(
                    "LAB_TRACKER_USERNAME and LAB_TRACKER_PASSWORD are required "
                    "when the Lab Tracker API has authentication enabled."
                )
            return None
        response = self._transport.send(
            "POST",
            "/auth/login",
            json={"username": username, "password": password},
        )
        if response.status_code == 422:
            raise _response_exception(LTValidationError, response)
        if response.status_code == 409:
            raise _response_exception(LTConflictError, response)
        if response.status_code >= 400:
            raise _response_exception(LTAPIError, response)
        payload = _response_json(response)
        try:
            token = str(payload["data"]["access_token"])
        except (KeyError, TypeError) as exc:
            raise LTAPIError("Login response did not include an access token.") from exc
        self._access_token = token
        self._supplied_access_token = False
        return token

    @staticmethod
    def _data_record(payload: JsonObject) -> LTRecord:
        data = payload.get("data")
        if not isinstance(data, dict):
            raise LTAPIError("Lab Tracker API response did not include an object data field.")
        return _record(data)


def first_line_marker(content: str) -> str:
    for line in content.splitlines():
        marker = line.strip()
        if marker:
            return marker
    return ""


def _canonical_note_content(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n").strip()


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    resolved = Path(path).expanduser()
    try:
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise LTValidationError(f"Could not read evidence file {resolved}: {exc}") from exc
    return digest.hexdigest()


def _bytes_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _read_non_empty_file(path: Path, *, empty_message: str) -> bytes:
    # One descriptor, checked as a regular file and size-capped through that
    # descriptor, so a path swapped after the caller's checks (to a FIFO, a
    # device, or a larger file) is refused instead of blocking the read or
    # overrunning the cap.
    try:
        with open_regular_file(path) as handle:
            size = os.fstat(handle.fileno()).st_size
            payload = b"" if size > MAX_UPLOAD_BYTES else handle.read(MAX_UPLOAD_BYTES + 1)
    except NotRegularFileError as exc:
        raise LTValidationError(f"Evidence path is not a file: {path}") from exc
    except OSError as exc:
        raise LTValidationError(f"Could not read evidence file {path}: {exc}") from exc
    if size > MAX_UPLOAD_BYTES or len(payload) > MAX_UPLOAD_BYTES:
        raise LTValidationError(
            f"Upload file is {max(size, len(payload))} bytes, over the "
            f"{MAX_UPLOAD_BYTES}-byte limit: {path}"
        )
    if not payload:
        raise LTValidationError(empty_message)
    return payload


def declared_targets(
    *,
    question_id: str | None = None,
    session_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
) -> list[EntityRef]:
    """Note targets for the context an adapter declared at capture time.

    Deterministic order (question, session, then datasets as given, without
    duplicates); blank ids are skipped. The server validates every target
    against the project, so a stale id fails the sync loudly instead of
    landing as metadata only.
    """

    refs: list[EntityRef] = []
    if question_id and question_id.strip():
        refs.append(EntityRef("question", question_id))
    if session_id and session_id.strip():
        refs.append(EntityRef("session", session_id))
    seen_dataset_ids: set[str] = set()
    for dataset_id in dataset_ids or ():
        cleaned = str(dataset_id).strip()
        if not cleaned or cleaned in seen_dataset_ids:
            continue
        seen_dataset_ids.add(cleaned)
        refs.append(EntityRef("dataset", cleaned))
    return refs


def resolve_declared_question(
    question_id: str | None,
    default_question_id: str | None,
) -> tuple[str | None, str | None]:
    """Pick the declared question and label where it came from.

    An explicit id wins and is ``explicit``; otherwise the tool's configured
    default is used and labelled ``config_default``; with neither, both are
    ``None``.
    """

    if question_id and question_id.strip():
        return question_id.strip(), DECLARED_TARGET_SOURCE_EXPLICIT
    if default_question_id and default_question_id.strip():
        return default_question_id.strip(), DECLARED_TARGET_SOURCE_CONFIG_DEFAULT
    return None, None


def declared_target_source_for(
    *,
    question_id: str | None,
    question_id_source: str | None,
    dataset_ids: Sequence[str],
) -> str | None:
    """Label for a note's declared targets, or None when nothing was recorded.

    The question's recorded source wins; datasets are always declared per
    capture, so a dataset-only event is explicit. A legacy event with a
    question but no recorded source gets no label: absence means "not
    recorded", never a guess.
    """

    if question_id:
        return validate_declared_target_source(question_id_source)
    if dataset_ids:
        return DECLARED_TARGET_SOURCE_EXPLICIT
    return None


def validate_declared_target_source(value: object) -> str | None:
    """Normalise a recorded declared-target source; unknown labels are errors."""

    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned not in DECLARED_TARGET_SOURCES:
        raise LTValidationError(
            f"Unknown declared target source {cleaned!r}; "
            f"expected one of {', '.join(DECLARED_TARGET_SOURCES)}."
        )
    return cleaned


def build_evidence_metadata(
    *,
    source_provider: str,
    source_uri: str,
    source_external_id: str,
    content_hash: str,
    capture_kind: str,
    adapter: str,
    title: str,
    observed_at: str | datetime | None = None,
    metadata: Mapping[str, NoteMetadataScalar] | None = None,
) -> dict[str, NoteMetadataScalar]:
    resolved_metadata = dict(_validate_metadata(metadata) or {})
    observed = observed_at
    if isinstance(observed, datetime):
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        observed = observed.astimezone(timezone.utc).isoformat()
    elif observed is None:
        observed = datetime.now(timezone.utc).isoformat()
    resolved_metadata.update(
        {
            "evidence_source_provider": _require_non_empty(
                source_provider,
                "source_provider",
            ),
            "evidence_source_uri": _require_non_empty(source_uri, "source_uri"),
            "evidence_source_external_id": _require_non_empty_preserved(
                source_external_id,
                "source_external_id",
            ),
            "evidence_source_observed_at": _require_non_empty(
                str(observed),
                "observed_at",
            ),
            "evidence_capture_kind": _require_non_empty(capture_kind, "capture_kind"),
            "evidence_content_hash": _require_non_empty(content_hash, "content_hash"),
            "evidence_adapter": _require_non_empty(adapter, "adapter"),
            "evidence_title": _require_non_empty(title, "title"),
        }
    )
    return resolved_metadata


def evidence_note_matches(
    note: Mapping[str, Any],
    *,
    source_provider: str,
    source_external_id: str,
    content_hash: str,
) -> bool:
    return _evidence_note_key(note) == (source_provider, source_external_id, content_hash)


def _evidence_note_key(note: Mapping[str, Any]) -> EvidenceNoteKey | None:
    metadata = note.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    provider = str(metadata.get("evidence_source_provider") or "")
    external_id = str(metadata.get("evidence_source_external_id") or "")
    content_hash = str(metadata.get("evidence_content_hash") or "")
    if not provider or not external_id or not content_hash:
        return None
    return provider, external_id, content_hash


def ids(path: str | Path = "lt_ids.json") -> dict[str, str]:
    resolved = Path(path)
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LTError(f"{resolved} not found.") from exc
    if not isinstance(payload, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in payload.items()
    ):
        raise LTValidationError(f"{resolved} must contain a JSON object of string ids.")
    return payload


def client_from_env() -> LabTracker:
    return LabTracker.from_env()


_default_client_instance: LabTracker | None = None


def _default_client() -> LabTracker:
    global _default_client_instance
    if _default_client_instance is None:
        _default_client_instance = client_from_env()
    return _default_client_instance


class _LazyLabTrackerClient:
    """Module-level proxy over a lazily built, cached default client.

    Attribute access delegates to a cached singleton so the module-level helper
    functions share one client. Using the proxy as a context manager builds a
    *fresh* client that owns its own lifetime, so ``with client as lt:`` closes
    only that fresh client and never the shared singleton — later helper calls
    can never end up attached to a closed httpx client.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(_default_client(), name)

    def __enter__(self) -> LabTracker:
        context_client = client_from_env()
        self.__dict__.setdefault("_context_clients", []).append(context_client)
        return context_client

    def __exit__(self, *exc_info: object) -> None:
        context_clients = self.__dict__.get("_context_clients")
        if context_clients:
            context_clients.pop().close()

    def close(self) -> None:
        """Close and clear the cached singleton.

        The next attribute access rebuilds it from the environment, so callers
        can deterministically recycle the client (e.g. after changing env or
        profile settings).
        """
        global _default_client_instance
        if _default_client_instance is not None:
            _default_client_instance.close()
            _default_client_instance = None


client = _LazyLabTrackerClient()


def health() -> JsonObject:
    return client.health()


def readiness() -> JsonObject:
    return client.readiness()


def list_projects(**kwargs: Any) -> list[LTRecord]:
    return client.list_projects(**kwargs)


def list_questions(**kwargs: Any) -> list[LTRecord]:
    return client.list_questions(**kwargs)


def list_notes(**kwargs: Any) -> list[LTRecord]:
    return client.list_notes(**kwargs)


def list_sessions(**kwargs: Any) -> list[LTRecord]:
    return client.list_sessions(**kwargs)


def create_data_store(**kwargs: Any) -> LTRecord:
    return client.create_data_store(**kwargs)


def register_acquisition_output(session_id: str, **kwargs: Any) -> LTRecord:
    return client.register_acquisition_output(session_id, **kwargs)


def list_datasets(**kwargs: Any) -> list[LTRecord]:
    return client.list_datasets(**kwargs)


def list_analyses(**kwargs: Any) -> list[LTRecord]:
    return client.list_analyses(**kwargs)


def list_claims(**kwargs: Any) -> list[LTRecord]:
    return client.list_claims(**kwargs)


def list_visualizations(**kwargs: Any) -> list[LTRecord]:
    return client.list_visualizations(**kwargs)


def list_goals(**kwargs: Any) -> list[LTRecord]:
    return client.list_goals(**kwargs)


def ara_artifact(scope: str, entity_id: str, **kwargs: Any) -> JsonObject:
    return client.ara_artifact(scope, entity_id, **kwargs)


def next_questions(**kwargs: Any) -> JsonObject:
    return client.next_questions(**kwargs)


def find_project_by_name(name: str) -> LTRecord | None:
    return client.find_project_by_name(name)


def find_question_by_text(project_id: str, text: str) -> LTRecord | None:
    return client.find_question_by_text(project_id, text)


def find_note_by_marker(project_id: str, marker: str) -> LTRecord | None:
    return client.find_note_by_marker(project_id, marker)


def get_or_create_project(**kwargs: Any) -> GetOrCreateResult:
    return client.get_or_create_project(**kwargs)


def get_or_create_question(**kwargs: Any) -> GetOrCreateResult:
    return client.get_or_create_question(**kwargs)


def upsert_project(**kwargs: Any) -> LTRecord:
    return client.upsert_project(**kwargs)


def upsert_question(**kwargs: Any) -> LTRecord:
    return client.upsert_question(**kwargs)


def upsert_note(**kwargs: Any) -> LTRecord:
    return client.upsert_note(**kwargs)


def activate_question(question_id: str) -> LTRecord:
    return client.activate_question(question_id)


def commit_note(note_id: str) -> LTRecord:
    return client.commit_note(note_id)


def quick_capture(text: str | bytes, **kwargs: Any) -> LTRecord:
    return client.quick_capture(text, **kwargs)


def find_evidence_note(**kwargs: Any) -> LTRecord | None:
    return client.find_evidence_note(**kwargs)


def upload_note_file(**kwargs: Any) -> LTRecord:
    return client.upload_note_file(**kwargs)


def import_evidence_file(**kwargs: Any) -> EvidenceImportResult:
    return client.import_evidence_file(**kwargs)


def create_analysis_graph_draft(note_id: str) -> LTRecord:
    return client.create_analysis_graph_draft(note_id)


def _record(payload: Any) -> LTRecord:
    if not isinstance(payload, dict):
        raise LTAPIError("Lab Tracker API returned a non-object record.")
    return LTRecord(payload)


def _format_conflicts(conflicts: dict[str, tuple[Any, Any]]) -> str:
    return "; ".join(
        f"{field}: existing={existing!r} supplied={supplied!r}"
        for field, (existing, supplied) in conflicts.items()
    )


def _project_field_conflicts(
    existing: LTRecord, *, description: str | Any, status: str | None | Any
) -> dict[str, tuple[Any, Any]]:
    conflicts: dict[str, tuple[Any, Any]] = {}
    if description is not _UNSET:
        existing_desc = str(existing.get("description") or "")
        supplied_desc = str(description or "").strip()
        if existing_desc != supplied_desc:
            conflicts["description"] = (existing_desc, supplied_desc)
    if status is not _UNSET and status is not None:
        existing_status = str(existing.get("status") or "")
        if existing_status != status:
            conflicts["status"] = (existing_status, status)
    return conflicts


def _question_field_conflicts(
    existing: LTRecord,
    *,
    question_type: str | Any,
    status: str | None | Any,
    hypothesis: str | None | Any,
    parent_question_ids: Sequence[str] | None | Any,
) -> dict[str, tuple[Any, Any]]:
    conflicts: dict[str, tuple[Any, Any]] = {}
    if question_type is not _UNSET:
        existing_type = str(existing.get("question_type") or "")
        if existing_type != question_type:
            conflicts["question_type"] = (existing_type, question_type)
    if status is not _UNSET and status is not None:
        existing_status = str(existing.get("status") or "")
        if existing_status != status:
            conflicts["status"] = (existing_status, status)
    if hypothesis is not _UNSET:
        existing_hyp = str(existing.get("hypothesis") or "").strip()
        supplied_hyp = str(hypothesis or "").strip()
        if existing_hyp != supplied_hyp:
            conflicts["hypothesis"] = (existing_hyp, hypothesis)
    if parent_question_ids is not _UNSET:
        existing_parents = {str(item) for item in (existing.get("parent_question_ids") or [])}
        supplied_parents = {str(item) for item in (parent_question_ids or [])}
        if existing_parents != supplied_parents:
            conflicts["parent_question_ids"] = (
                sorted(existing_parents),
                sorted(supplied_parents),
            )
    return conflicts


def _validate_limit(limit: int) -> int:
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise LTValidationError(f"limit must be between 1 and {MAX_PAGE_SIZE}.")
    return limit


def _page_total(
    payload: JsonObject, offset: int, count: int, previous: int | None
) -> int | None:
    """Do not let a partial lookup stand in for an absent record."""
    if "meta" not in payload and previous is None:
        return None  # Legacy lists use a short page to signal the end.
    meta = payload.get("meta")
    total = meta.get("total") if isinstance(meta, dict) else None
    if type(total) is not int or total < 0:
        raise LTAPIError("Invalid list total. Retry the request.")
    if (
        (previous is not None and total != previous)
        or (not count and offset < total)
        or (count and offset + count > total)
    ):
        raise LTAPIError("The list changed while loading. Retry the request.")
    return total


def _validate_offset(offset: int) -> int:
    if offset < 0:
        raise LTValidationError("offset must be 0 or greater.")
    return offset


def _require_non_empty(value: str, field_name: str) -> str:
    cleaned = str(value).strip()
    if not cleaned:
        raise LTValidationError(f"{field_name} must not be empty.")
    return cleaned


def _require_non_empty_preserved(value: str, field_name: str) -> str:
    resolved = str(value)
    if not resolved.strip():
        raise LTValidationError(f"{field_name} must not be empty.")
    return resolved


def _validate_store_authority_grant_id(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_STORE_AUTHORITY_GRANT_ID_LENGTH
    ):
        raise LTValidationError(
            "authority_grant_id must be a non-empty string of at most "
            f"{_MAX_STORE_AUTHORITY_GRANT_ID_LENGTH} characters."
        )
    return value


def _validate_optional_enum(
    value: str | None,
    *,
    field_name: str,
    allowed_values: tuple[str, ...],
) -> str | None:
    if value is None:
        return None
    return _validate_enum(value, field_name=field_name, allowed_values=allowed_values)


def _validate_enum(
    value: str,
    *,
    field_name: str,
    allowed_values: tuple[str, ...],
) -> str:
    cleaned = str(value).strip().lower()
    if cleaned not in allowed_values:
        allowed_text = ", ".join(allowed_values)
        raise LTValidationError(f"Invalid {field_name} {value!r}. Allowed values: {allowed_text}.")
    return cleaned


def _validate_metadata(
    metadata: Mapping[str, NoteMetadataScalar] | None,
) -> dict[str, NoteMetadataScalar] | None:
    if metadata is None:
        return None
    validated: dict[str, NoteMetadataScalar] = {}
    for key, value in metadata.items():
        if not isinstance(key, str) or not key.strip():
            raise LTValidationError("metadata keys must be non-empty strings.")
        if not isinstance(value, (str, bool, int, float)):
            raise LTValidationError("metadata values must be strings, numbers, or booleans.")
        validated[key] = value
    return validated


def _normalize_entity_ref(ref: EntityRef | Mapping[str, Any] | tuple[str, str] | str) -> JsonObject:
    if isinstance(ref, EntityRef):
        return ref.to_payload()
    if isinstance(ref, str):
        entity_type, separator, entity_id = ref.partition(":")
        if not separator:
            raise LTValidationError(f"Bad entity ref string {ref!r}; expected 'kind:uuid'.")
        return EntityRef(entity_type, entity_id).to_payload()
    if isinstance(ref, tuple):
        if len(ref) != 2:
            raise LTValidationError("Entity ref tuples must be (entity_type, entity_id).")
        return EntityRef(str(ref[0]), str(ref[1])).to_payload()
    if isinstance(ref, Mapping):
        try:
            entity_type = ref["entity_type"]
            entity_id = ref["entity_id"]
        except KeyError as exc:
            raise LTValidationError(
                "Entity ref mappings must include entity_type and entity_id."
            ) from exc
        return EntityRef(str(entity_type), str(entity_id)).to_payload()
    raise LTValidationError(f"Unsupported entity ref: {ref!r}")


def _require_completed_response(method: str, response: httpx.Response) -> None:
    # A pending job, partial body or redirect can contain a plausible record.
    # A replayed create can return 200, and a new record returns 201.
    if response.status_code == 200 or (method == "POST" and response.status_code == 201):
        return
    raise LTAPIError(
        f"Could not confirm a complete response (HTTP {response.status_code}). "
        "Check the saved result before retrying."
    )


def _response_json(response: httpx.Response) -> JsonObject:
    try:
        payload = response.json()
    except ValueError as exc:
        raise LTAPIError("Lab Tracker API returned non-JSON content.") from exc
    if not isinstance(payload, dict):
        raise LTAPIError("Lab Tracker API returned a non-object JSON payload.")
    return payload


def _response_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"Lab Tracker API returned HTTP {response.status_code}: {response.text}"
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        detail = payload.get("detail")
        if detail:
            return str(detail)
    return f"Lab Tracker API returned HTTP {response.status_code}: {payload}"


_ResponseErrorT = TypeVar("_ResponseErrorT", bound=LTError)


def _response_exception(
    error_type: type[_ResponseErrorT], response: httpx.Response
) -> _ResponseErrorT:
    """The client exception for an error response, carrying its status and code."""

    error = error_type(_response_error(response))
    error.status_code = response.status_code
    error.error_code = _response_error_field(response, "code")
    error.error_message = _response_error_field(response, "message")
    return error


def _response_error_field(response: httpx.Response, field: str) -> str | None:
    """A string field of the response's ``error`` envelope, when it has one."""

    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    value = error.get(field)
    return value if isinstance(value, str) else None
