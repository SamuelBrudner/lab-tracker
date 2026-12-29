"""Pydantic schemas for API requests and responses.

The API returns domain models (defined in :mod:`lab_tracker.models`) directly inside
Envelope/ListEnvelope wrappers. Request payloads use purpose-built schemas below.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Annotated, Any, ClassVar, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import CoreSchema, core_schema

from lab_tracker.ai_model_audit import AIModelStatus
from lab_tracker.auth import Role
from lab_tracker.claim_effective_status import ClaimInterpretation
from lab_tracker.data_store_definition import (
    DATA_STORE_CREDENTIAL_REF_MAX_LENGTH,
    DATA_STORE_ENDPOINT_MAX_LENGTH,
    DATA_STORE_NAME_MAX_LENGTH,
    DATA_STORE_ROOT_MAX_LENGTH,
)
from lab_tracker.db import Base
from lab_tracker.db_models import (
    AcquisitionOutputModel,
    AnalysisModel,
    ExperimentModel,
    GoalModel,
    InvitationModel,
    ProjectGroupModel,
    ProjectModel,
    UserModel,
    VisualizationModel,
)
from lab_tracker.goals_attributes import validate_goal_attributes
from lab_tracker.models import (
    EVIDENCE_CONTENT_HASH_MAX_LENGTH,
    EVIDENCE_CONTENT_HASH_METADATA_KEY,
    Analysis,
    AnalysisStatus,
    Claim,
    ClaimConfidence,
    ClaimEffectiveStatus,
    ClaimInput,
    ClaimRelation,
    ClaimStatus,
    DatasetCommitManifestInput,
    DatasetFile,
    DatasetStatus,
    DataStore,
    DelegatedCurationPolicy,
    EntityOrigin,
    EntityRef,
    EntityType,
    ExperimentStatus,
    ExplorationNode,
    ExplorationNodeStatus,
    ExplorationNodeType,
    ExternalArtifactReference,
    ExternalContextPolicy,
    Goal,
    GoalLink,
    GoalLinkStatus,
    GoalRelation,
    GoalStatus,
    GoalType,
    GraphChangeOperationStatus,
    GraphChangeSet,
    GraphChangeSetStatus,
    GraphDraftBatchRunStatus,
    GraphDraftMode,
    GraphDraftPurpose,
    GraphOperationRejectReason,
    GroupMembership,
    Note,
    NoteArchiveReason,
    NoteMetadataScalar,
    NoteStatus,
    OwnershipReassignment,
    ProjectCoverageSummary,
    ProjectGroup,
    ProjectGroupKind,
    ProjectMembership,
    ProjectMembershipRole,
    ProjectStatus,
    ProvenanceLink,
    ProvenanceLinkStatus,
    Question,
    QuestionLink,
    QuestionRefactor,
    QuestionStatus,
    QuestionType,
    SessionStatus,
    SessionType,
    StoreCapability,
    StoreKind,
    SupervisionEdge,
    Visualization,
    VisualizationInput,
    normalize_scalar_metadata,
)
from lab_tracker.store_authority_registry import MAX_STORE_AUTHORITY_GRANT_ID_LENGTH

T = TypeVar("T")


def _check_utc_range(value: datetime) -> datetime:
    """Keep the submitted offset and each endpoint's rules for naive times."""
    if value.tzinfo is not None:
        try:
            value.astimezone(timezone.utc)
        except OverflowError as exc:
            raise ValueError("Timestamp is outside the supported UTC range.") from exc
    return value


RequestTimestamp = Annotated[datetime, AfterValidator(_check_utc_range)]


def _non_blank_string(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


NonBlankStr = Annotated[str, Field(min_length=1), AfterValidator(_non_blank_string)]


def _orm_string_length(model: type[Base], column: str) -> int:
    """Return the VARCHAR length of an ORM column so request limits cannot drift.

    SQLite ignores declared lengths while Postgres rejects over-long values with
    a DataError (HTTP 500), so request schemas bound every string they store in a
    ``String(n)`` column by the same ``n`` and fail with a 422 on every backend.
    """

    length = getattr(model.__table__.columns[column].type, "length", None)
    if not isinstance(length, int):
        raise RuntimeError(f"{model.__name__}.{column} is not a bounded string column.")
    return length


# Bounded request strings: the constraint sits on the plain ``str`` so pydantic
# reports ``string_too_long`` before the non-blank check runs.
ProjectNameStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(ProjectModel, "name")),
    AfterValidator(_non_blank_string),
]
ProjectDescriptionStr = Annotated[
    str,
    Field(max_length=_orm_string_length(ProjectModel, "description")),
]
ProjectGroupNameStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(ProjectGroupModel, "name")),
    AfterValidator(_non_blank_string),
]
ProjectGroupDescriptionStr = Annotated[
    str,
    Field(max_length=_orm_string_length(ProjectGroupModel, "description")),
]
ExperimentNameStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(ExperimentModel, "name")),
    AfterValidator(_non_blank_string),
]
AnalysisMethodHashStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(AnalysisModel, "method_hash")),
    AfterValidator(_non_blank_string),
]
AnalysisCodeVersionStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(AnalysisModel, "code_version")),
    AfterValidator(_non_blank_string),
]
AnalysisEnvironmentHashStr = Annotated[
    str,
    Field(max_length=_orm_string_length(AnalysisModel, "environment_hash")),
]
VisualizationTypeStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(VisualizationModel, "viz_type")),
    AfterValidator(_non_blank_string),
]
VisualizationFilePathStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(VisualizationModel, "file_path")),
    AfterValidator(_non_blank_string),
]
AcquisitionFilePathStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(AcquisitionOutputModel, "file_path")),
    AfterValidator(_non_blank_string),
]
AcquisitionChecksumStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(AcquisitionOutputModel, "checksum")),
    AfterValidator(_non_blank_string),
]
GoalTitleStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(GoalModel, "title")),
    AfterValidator(_non_blank_string),
]
GoalExternalRefStr = Annotated[
    str,
    Field(max_length=_orm_string_length(GoalModel, "external_ref")),
]
UsernameStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(UserModel, "username")),
    AfterValidator(_non_blank_string),
]
InvitationEmailStr = Annotated[
    str,
    Field(min_length=1, max_length=_orm_string_length(InvitationModel, "email")),
    AfterValidator(_non_blank_string),
]


def _unique_uuid_list(value: list[UUID] | None) -> list[UUID] | None:
    if value is None:
        return None
    if len(set(value)) != len(value):
        raise ValueError("Duplicate id in list.")
    return value


def _normalize_note_metadata_for_request(
    metadata: dict[str, NoteMetadataScalar] | None,
) -> dict[str, str] | None:
    if metadata is None:
        return None
    cleaned = normalize_scalar_metadata(metadata, preserve_evidence_id=True)
    content_hash = cleaned.get(EVIDENCE_CONTENT_HASH_METADATA_KEY)
    if content_hash is not None and len(content_hash) > EVIDENCE_CONTENT_HASH_MAX_LENGTH:
        # Mirrored into the indexed notes.evidence_content_hash String column,
        # so an over-long value must be a 422 here, not a database error.
        raise ValueError(
            f"{EVIDENCE_CONTENT_HASH_METADATA_KEY} must be at most "
            f"{EVIDENCE_CONTENT_HASH_MAX_LENGTH} characters."
        )
    return cleaned


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Origins a direct write may declare. The other two are assigned by the
# graph-draft review path (ai_suggested on drafting, user_revised on edit).
DIRECT_WRITE_ORIGINS = frozenset({EntityOrigin.USER, EntityOrigin.AI_EXECUTED})


class OriginDeclaringRequest(RequestModel):
    """Create request that self-declares who authored the record."""

    origin: EntityOrigin = Field(
        default=EntityOrigin.USER,
        description=(
            "Self-declared record origin for a direct write: user (a person authored "
            "it) or ai_executed (an agent authored it on the user's request). "
            "ai_suggested/user_revised are reserved for the graph-draft review path."
        ),
    )

    @field_validator("origin")
    @classmethod
    def _origin_is_a_direct_write_origin(cls, value: EntityOrigin) -> EntityOrigin:
        if value not in DIRECT_WRITE_ORIGINS:
            raise ValueError("origin must be one of: user, ai_executed")
        return value


class PatchRequestModel(RequestModel):
    """Request model whose subclasses declare fields that reject explicit null."""

    non_nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_null_for_non_nullable_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        for field_name in cls.non_nullable_fields:
            if field_name in value and value[field_name] is None:
                raise ValueError(f"{field_name} must not be null.")
        return value


class _ValidatedAsRequest:
    """Validate a nested domain model through its closed request-side twin.

    Domain models keep pydantic's default ``extra="ignore"`` so stored and
    provider-produced data stay readable, but inside a request payload an unknown
    or misspelled nested key must fail like a top-level one does under
    ``RequestModel``. The annotated field validates with ``request_model``
    (``extra="forbid"``) and then re-validates the provided fields as the domain
    type, so callers still receive plain domain instances and responses still
    serialize through the domain schema.
    """

    def __init__(self, request_model: type[BaseModel]) -> None:
        self.request_model = request_model

    def __get_pydantic_core_schema__(
        self,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        return core_schema.chain_schema(
            [
                handler.generate_schema(self.request_model),
                core_schema.no_info_plain_validator_function(_as_domain_payload),
                handler(source_type),
            ]
        )


def _as_domain_payload(value: BaseModel) -> dict[str, Any]:
    return value.model_dump(exclude_unset=True)


_CLOSED_NESTED_CONFIG = ConfigDict(from_attributes=True, extra="forbid")


class EntityRefRequest(EntityRef):
    model_config = _CLOSED_NESTED_CONFIG


class QuestionLinkRequest(QuestionLink):
    model_config = _CLOSED_NESTED_CONFIG


class DatasetFileRequest(DatasetFile):
    model_config = _CLOSED_NESTED_CONFIG


class ExternalArtifactReferenceRequest(ExternalArtifactReference):
    model_config = ConfigDict(from_attributes=True, frozen=True, extra="forbid")


class DatasetCommitManifestInputRequest(DatasetCommitManifestInput):
    model_config = _CLOSED_NESTED_CONFIG

    files: list[DatasetFileRequest] = Field(default_factory=list)
    external_artifacts: list[ExternalArtifactReferenceRequest] = Field(default_factory=list)


class ClaimInputRequest(ClaimInput):
    model_config = ConfigDict(from_attributes=True, frozen=True, extra="forbid")

    external_citations: list[ExternalArtifactReferenceRequest] = Field(default_factory=list)


class VisualizationInputRequest(VisualizationInput):
    model_config = ConfigDict(from_attributes=True, frozen=True, extra="forbid")

    viz_type: VisualizationTypeStr
    file_path: VisualizationFilePathStr


EntityRefIn = Annotated[EntityRef, _ValidatedAsRequest(EntityRefRequest)]
QuestionLinkIn = Annotated[QuestionLink, _ValidatedAsRequest(QuestionLinkRequest)]
DatasetCommitManifestIn = Annotated[
    DatasetCommitManifestInput,
    _ValidatedAsRequest(DatasetCommitManifestInputRequest),
]
ExternalArtifactReferenceIn = Annotated[
    ExternalArtifactReference,
    _ValidatedAsRequest(ExternalArtifactReferenceRequest),
]
ClaimInputIn = Annotated[ClaimInput, _ValidatedAsRequest(ClaimInputRequest)]
VisualizationInputIn = Annotated[
    VisualizationInput,
    _ValidatedAsRequest(VisualizationInputRequest),
]


class Envelope(BaseModel, Generic[T]):
    data: T
    meta: dict[str, Any] | None = None


class PaginationMeta(BaseModel):
    limit: int = Field(..., ge=1)
    offset: int = Field(..., ge=0)
    total: int = Field(..., ge=0)


class ListEnvelope(BaseModel, Generic[T]):
    data: list[T]
    meta: PaginationMeta


class ErrorIssue(BaseModel):
    field: str | None = None
    message: str


class ErrorInfo(BaseModel):
    code: str
    message: str
    issues: list[ErrorIssue] | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorInfo


class AuthUserRead(BaseModel):
    user_id: UUID
    username: str
    role: Role
    created_at: datetime


class AuthInvitationRead(BaseModel):
    invitation_id: UUID
    email: str
    role: Role
    status: str
    invite_url: str | None = None
    mailto_url: str | None = None
    expires_at: datetime
    created_at: datetime
    consumed_at: datetime | None = None
    revoked_at: datetime | None = None
    warning: str | None = None


class AuthBootstrapStatus(BaseModel):
    has_users: bool
    bootstrap_admin_configured: bool
    first_admin_available: bool
    bootstrap_token: str | None = None
    bootstrap_token_warning: str | None = None


class AuthSetupReadiness(BaseModel):
    scheduler_enabled: bool
    background_worker_enabled: bool
    provider: str
    provider_credential_configured: bool
    source_revision: str
    ai_models: list[AIModelStatus] = Field(default_factory=list)


class AuthTokenRead(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: AuthUserRead


class PersonalAccessTokenCreate(RequestModel):
    label: Annotated[str, Field(min_length=1, max_length=150), AfterValidator(_non_blank_string)]
    role: Role = Role.VIEWER
    read_only: bool = True
    # "all" keeps the role-based service policy; "batch_run_due" narrows the token
    # to POST /batches/run-due only (the daily-review scheduler credential);
    # "stage_evidence" allows reads plus staged-note capture/patching, draft
    # requests, transcription, and evidence-bundle previews, never a commit;
    # "graph_curate" adds run-now batches and accepting/committing graph drafts,
    # honoured only where the project owner has delegated curation.
    scope: Literal["all", "batch_run_due", "stage_evidence", "graph_curate"] = "all"
    expires_at: datetime


class PersonalAccessTokenRead(BaseModel):
    token_id: UUID
    label: str
    role: Role = Field(description="Role stored when the token was issued.")
    effective_role: Role = Field(
        description=(
            "Role the token acts with now: the lower of role and the owner's current role."
        )
    )
    read_only: bool
    scope: str
    expires_at: datetime
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class PersonalAccessTokenIssuedRead(PersonalAccessTokenRead):
    secret: str


class AuthRegisterRequest(RequestModel):
    username: UsernameStr
    password: NonBlankStr
    password_confirmation: NonBlankStr | None = None
    role: Role = Role.VIEWER
    bootstrap_token: NonBlankStr | None = None
    invite_token: NonBlankStr | None = None

    @model_validator(mode="after")
    def _validate_invitation_password_confirmation(self) -> AuthRegisterRequest:
        if self.invite_token is None:
            return self
        if self.password_confirmation is None:
            raise ValueError("Password confirmation is required for invited accounts.")
        if self.password != self.password_confirmation:
            raise ValueError("Password confirmation does not match.")
        return self


class AuthUserUpdate(PatchRequestModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"minProperties": 1},
    )
    non_nullable_fields = frozenset({"password", "role"})

    password: NonBlankStr | SkipJsonSchema[None] = None
    role: Role | SkipJsonSchema[None] = None

    @model_validator(mode="after")
    def _require_password_or_role(self) -> AuthUserUpdate:
        if not self.model_fields_set:
            raise ValueError("At least one of password or role must be provided.")
        return self


class AuthInvitationCreate(RequestModel):
    email: InvitationEmailStr
    role: Role = Role.EDITOR


class AuthLoginRequest(RequestModel):
    username: NonBlankStr
    password: NonBlankStr


class DeviceEnrollmentCreate(RequestModel):
    ttl_minutes: int | None = Field(default=None, ge=1, le=60)


class DeviceEnrollmentRead(BaseModel):
    enrollment_id: UUID
    offer_token: str
    expires_at: datetime
    enrollment_url: str
    enrollment_qr_svg: str


class SessionCaptureLink(BaseModel):
    """A phone-scannable link that opens capture with this session preselected."""

    session_id: UUID
    project_id: UUID
    capture_url: str
    capture_qr_svg: str


class DeviceConsumeRequest(RequestModel):
    offer_token: NonBlankStr
    label: Annotated[str, Field(min_length=1, max_length=150), AfterValidator(_non_blank_string)]


class DeviceTokenRead(BaseModel):
    device_token_id: UUID
    label: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class DeviceConsumeRead(BaseModel):
    device_token_id: UUID
    secret: str
    label: str
    created_at: datetime


class NoteRawDownloadRead(BaseModel):
    storage_id: UUID
    filename: str
    content_type: str
    size_bytes: int
    checksum: str
    content_base64: str


class NoteRawTextRead(BaseModel):
    storage_id: UUID
    filename: str
    content_type: str
    size_bytes: int
    checksum: str
    text: str
    truncated: bool
    included_bytes: int
    omitted_bytes: int


class ProjectCreate(RequestModel):
    name: ProjectNameStr
    description: ProjectDescriptionStr | None = None
    status: ProjectStatus | None = None
    group_id: UUID | None = None
    client_capture_id: str | None = None


class ProjectUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"name", "description", "status"})

    name: ProjectNameStr | SkipJsonSchema[None] = None
    description: ProjectDescriptionStr | SkipJsonSchema[None] = None
    status: ProjectStatus | SkipJsonSchema[None] = None
    group_id: UUID | None = None


class ProjectGroupCreate(RequestModel):
    name: ProjectGroupNameStr
    description: ProjectGroupDescriptionStr | None = None
    kind: ProjectGroupKind | None = None
    group_read_all: bool | None = None


class ProjectGroupUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"name", "description", "kind", "group_read_all"})

    name: ProjectGroupNameStr | SkipJsonSchema[None] = None
    description: ProjectGroupDescriptionStr | SkipJsonSchema[None] = None
    kind: ProjectGroupKind | SkipJsonSchema[None] = None
    group_read_all: bool | SkipJsonSchema[None] = None


class GroupMembershipCreate(RequestModel):
    user_id: UUID | None = None
    username: str | None = Field(default=None, min_length=1)
    role: ProjectMembershipRole


class GroupMembershipUpdate(RequestModel):
    role: ProjectMembershipRole


class GroupProjectMembershipBulkCreate(RequestModel):
    user_id: UUID | None = None
    username: str | None = Field(default=None, min_length=1)
    role: ProjectMembershipRole


ProjectGroupRead = ProjectGroup
GroupMembershipRead = GroupMembership


class ProjectAccessRead(BaseModel):
    project_id: UUID
    role: ProjectMembershipRole


class ProjectMembershipCreate(RequestModel):
    user_id: UUID | None = None
    username: str | None = Field(default=None, min_length=1)
    role: ProjectMembershipRole


class ProjectMembershipUpdate(RequestModel):
    role: ProjectMembershipRole


ProjectMembershipRead = ProjectMembership


class SupervisionEdgeCreate(RequestModel):
    supervisor_user_id: UUID
    supervisee_user_id: UUID
    started_at: RequestTimestamp | None = None
    ended_at: RequestTimestamp | None = None


class SupervisionEdgeUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {"supervisor_user_id", "supervisee_user_id", "started_at"}
    )

    supervisor_user_id: UUID | SkipJsonSchema[None] = None
    supervisee_user_id: UUID | SkipJsonSchema[None] = None
    started_at: RequestTimestamp | SkipJsonSchema[None] = None
    ended_at: RequestTimestamp | None = None


SupervisionEdgeRead = SupervisionEdge


class OwnershipReassignmentCreate(RequestModel):
    from_user_id: UUID
    to_user_id: UUID
    reason: str | None = None


OwnershipReassignmentRead = OwnershipReassignment


class QuestionCreate(OriginDeclaringRequest):
    project_id: UUID
    text: NonBlankStr
    question_type: QuestionType
    hypothesis: str | None = None
    status: QuestionStatus | None = None
    client_capture_id: str | None = None
    terminal_reason: NonBlankStr | None = None
    parent_question_ids: list[UUID] | None = None

    @field_validator("parent_question_ids")
    @classmethod
    def _parent_question_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class QuestionUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {"text", "question_type", "status", "parent_question_ids"}
    )

    text: NonBlankStr | SkipJsonSchema[None] = None
    question_type: QuestionType | SkipJsonSchema[None] = None
    hypothesis: str | None = None
    status: QuestionStatus | SkipJsonSchema[None] = None
    terminal_reason: NonBlankStr | None = None
    parent_question_ids: list[UUID] | SkipJsonSchema[None] = None

    @field_validator("parent_question_ids")
    @classmethod
    def _parent_question_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class QuestionRefactorReplacement(RequestModel):
    text: NonBlankStr
    question_type: QuestionType
    hypothesis: str | None = None
    status: QuestionStatus
    parent_question_ids: list[UUID] | None = None

    @field_validator("parent_question_ids")
    @classmethod
    def _parent_question_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class QuestionRefactorRequest(RequestModel):
    replacement: QuestionRefactorReplacement
    reason: NonBlankStr
    child_question_ids_to_reparent: list[UUID] = Field(default_factory=list)
    note_ids_to_retarget: list[UUID] = Field(default_factory=list)

    @field_validator("child_question_ids_to_reparent", "note_ids_to_retarget")
    @classmethod
    def _target_ids_unique(cls, value: list[UUID]) -> list[UUID]:
        return _unique_uuid_list(value) or []


class QuestionRefactorResult(BaseModel):
    source_question: Question
    replacement_question: Question
    refactor: QuestionRefactor


class ExperimentCreate(RequestModel):
    project_id: UUID
    name: ExperimentNameStr
    primary_question_id: UUID
    description: str | None = None


class ExperimentUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"name", "status"})

    name: ExperimentNameStr | SkipJsonSchema[None] = None
    description: str | None = None
    status: ExperimentStatus | SkipJsonSchema[None] = None


class DatasetCreate(OriginDeclaringRequest):
    project_id: UUID
    client_capture_id: str | None = None
    commit_manifest: DatasetCommitManifestIn | None = None
    commit_hash: str | None = None
    primary_question_id: UUID
    secondary_question_ids: list[UUID] | None = None
    status: DatasetStatus | None = None
    terminal_reason: NonBlankStr | None = None

    @field_validator("secondary_question_ids")
    @classmethod
    def _secondary_question_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class DatasetUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {"commit_manifest", "commit_hash", "status", "question_links"}
    )

    commit_manifest: DatasetCommitManifestIn | SkipJsonSchema[None] = None
    commit_hash: str | SkipJsonSchema[None] = None
    status: DatasetStatus | SkipJsonSchema[None] = None
    terminal_reason: NonBlankStr | None = None
    question_links: list[QuestionLinkIn] | SkipJsonSchema[None] = None


class NoteCreate(OriginDeclaringRequest):
    project_id: UUID
    raw_content: NonBlankStr
    transcribed_text: str | None = None
    targets: list[EntityRefIn] | None = None
    metadata: dict[str, NoteMetadataScalar] | None = None
    client_capture_id: str | None = None
    status: NoteStatus | None = None

    @field_validator("metadata")
    @classmethod
    def _metadata_normalized(
        cls,
        value: dict[str, NoteMetadataScalar] | None,
    ) -> dict[str, str] | None:
        return _normalize_note_metadata_for_request(value)


class NoteUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"targets", "metadata", "status"})

    transcribed_text: str | None = None
    targets: list[EntityRefIn] | SkipJsonSchema[None] = None
    metadata: dict[str, NoteMetadataScalar] | SkipJsonSchema[None] = None
    status: NoteStatus | SkipJsonSchema[None] = None

    @field_validator("metadata")
    @classmethod
    def _metadata_normalized(
        cls,
        value: dict[str, NoteMetadataScalar] | None,
    ) -> dict[str, str] | None:
        return _normalize_note_metadata_for_request(value)


class NoteTranscriptRequest(RequestModel):
    prompt: NonBlankStr | None = None


class NoteArchiveRequest(RequestModel):
    reason: NoteArchiveReason = NoteArchiveReason.ARCHIVED_UNREVIEWED


class MemberOnboardingCheckpointRequest(RequestModel):
    current_output_or_decision: NonBlankStr
    live_questions: list[NonBlankStr] = Field(min_length=1, max_length=3)
    strongest_recent_context: NonBlankStr
    next_move: NonBlankStr
    source_text: str | None = None
    as_of: RequestTimestamp | None = None

    @field_validator("live_questions")
    @classmethod
    def _unique_live_questions(cls, value: list[str]) -> list[str]:
        normalized = [item.strip().casefold() for item in value]
        if len(set(normalized)) != len(normalized):
            raise ValueError("live_questions must be unique")
        return value

    @field_validator("as_of")
    @classmethod
    def _aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("as_of must include a timezone offset")
        return value


class MemberOnboardingManualResolution(RequestModel):
    question_index: int = Field(ge=0, le=2)
    action: Literal["link_existing", "create_staged", "checkpoint_only"]
    existing_question_id: UUID | None = None

    @model_validator(mode="after")
    def _action_fields_match(self):
        if self.action == "link_existing" and self.existing_question_id is None:
            raise ValueError("link_existing requires existing_question_id")
        if self.action != "link_existing" and self.existing_question_id is not None:
            raise ValueError(
                "existing_question_id is only allowed for link_existing"
            )
        return self


class MemberOnboardingManualAlignmentRequest(RequestModel):
    resolutions: list[MemberOnboardingManualResolution] = Field(
        min_length=1,
        max_length=3,
    )

    @field_validator("resolutions")
    @classmethod
    def _unique_indexes(
        cls,
        value: list[MemberOnboardingManualResolution],
    ) -> list[MemberOnboardingManualResolution]:
        indexes = [item.question_index for item in value]
        if len(set(indexes)) != len(indexes):
            raise ValueError("Each question_index may appear only once")
        return value


class MemberOnboardingAiAlignmentRequest(RequestModel):
    external_provider_acknowledged: Literal[True]


class MemberOnboardingCapabilities(BaseModel):
    can_read: bool
    can_create_checkpoint: bool
    can_align: bool
    can_capture: bool
    can_commit: bool


class MemberOnboardingGuidedFields(BaseModel):
    current_output_or_decision: str
    live_questions: list[str]
    strongest_recent_context: str
    next_move: str
    source_text_present: bool = False


class MemberOnboardingQuestionResolution(BaseModel):
    question_index: int
    action: str
    question_id: UUID | None = None
    operation_id: UUID | None = None
    status: str | None = None


class MemberOnboardingAlignment(BaseModel):
    mode: Literal["none", "manual", "ai"] = "none"
    resolved_at: datetime | None = None
    question_resolutions: list[MemberOnboardingQuestionResolution] = Field(
        default_factory=list
    )
    draft: GraphChangeSet | None = None


class MemberOnboardingMapItem(BaseModel):
    question_index: int
    text: str
    source: Literal["shared", "pending", "personal"]
    status: str
    question_id: UUID | None = None
    operation_id: UUID | None = None


class MemberOnboardingRead(BaseModel):
    project_id: UUID
    role: ProjectMembershipRole
    capabilities: MemberOnboardingCapabilities
    state: Literal[
        "not_started",
        "checkpoint_ready",
        "alignment_ready",
        "awaiting_owner",
        "changes_requested",
        "rejected",
        "committed",
        "capture_pending",
        "complete",
    ]
    checkpoint: Note | None = None
    guided_fields: MemberOnboardingGuidedFields | None = None
    alignment: MemberOnboardingAlignment | None = None
    map_items: list[MemberOnboardingMapItem] = Field(default_factory=list)
    brief_markdown: str = ""
    first_capture: Note | None = None
    member_complete: bool = False
    owner_commit_pending: bool = False


class MemberOnboardingOwnerQueueItem(BaseModel):
    project_id: UUID
    checkpoint: Note
    draft: GraphChangeSet
    member_user_id: UUID | None = None
    member_username: str | None = None
    accepted_operation_count: int = 0


class GraphDraftOperationUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"payload", "status", "deferred"})

    payload: dict[str, Any] | SkipJsonSchema[None] = None
    status: GraphChangeOperationStatus | SkipJsonSchema[None] = None
    review_note: str | None = None
    deferred: bool | SkipJsonSchema[None] = None
    # Nullable on purpose: ``{"status": "rejected", "reject_reason": null}`` clears it.
    reject_reason: GraphOperationRejectReason | None = None


class GraphDraftCreateRequest(RequestModel):
    mode: GraphDraftMode = GraphDraftMode.GRAPH_CONTEXT
    user_hint: NonBlankStr | None = None
    # Required (true) when the configured drafting provider is external: the
    # note, its sources, and the project context leave the instance.
    external_provider_acknowledged: bool = False


class GraphDraftAnalysisCreateRequest(RequestModel):
    external_provider_acknowledged: bool = False


class GraphDraftCommitRequest(RequestModel):
    message: NonBlankStr


class GraphDraftReviewRequest(RequestModel):
    status: GraphChangeSetStatus
    note: NonBlankStr | None = None


class GraphDraftSubmitRequest(RequestModel):
    """Optional submit body; the note is recorded only when nothing was accepted."""

    review_note: NonBlankStr | None = None


class GraphDraftGroupDecisionRequest(RequestModel):
    operation_ids: list[UUID] = Field(min_length=1, max_length=1000)
    expected_revision: NonBlankStr
    decision: Literal["accepted", "rejected", "deferred", "resume"]
    reject_reason: GraphOperationRejectReason | None = None
    edits: dict[UUID, GraphDraftOperationUpdate] = Field(default_factory=dict)


class GraphDraftClarificationDecisionRequest(RequestModel):
    question: NonBlankStr
    decision: Literal["answered", "deferred", "resume"]
    answer: NonBlankStr | None = None


class GraphChangeSetSummary(BaseModel):
    change_set_id: UUID
    project_id: UUID
    source_note_id: UUID
    source_note_ids: list[UUID] = Field(default_factory=list)
    source_checksum: str | None = None
    source_content_type: str | None = None
    source_filename: str | None = None
    source_note_count: int
    batch_key: str | None = None
    batch_window_start: datetime | None = None
    batch_window_end: datetime | None = None
    provider: str
    model: str
    prompt_version: str
    draft_mode: GraphDraftMode
    purpose: GraphDraftPurpose
    summary: str = ""
    uncertain_fields: list[str] = Field(default_factory=list)
    clarification_requests: list[str] = Field(default_factory=list)
    status: GraphChangeSetStatus
    commit_message: str | None = None
    error_metadata: dict[str, Any] = Field(default_factory=dict)
    operation_count: int = 0
    deferred_count: int = 0
    triage_summary: dict[str, int] | None = None
    created_at: datetime
    created_by: str | None = None
    created_by_user_id: UUID | None = None
    created_by_username: str | None = None
    review_assignee: str | None = None
    review_assignee_user_id: UUID | None = None
    review_assignee_username: str | None = None
    updated_at: datetime
    submitted_at: datetime | None = None
    submitted_by: str | None = None
    submitted_by_username: str | None = None
    reviewed_at: datetime | None = None
    reviewed_by: str | None = None
    reviewed_by_username: str | None = None
    review_note: str | None = None
    committed_at: datetime | None = None
    committed_by: str | None = None
    committed_by_username: str | None = None


class GraphBatchSummary(GraphChangeSetSummary):
    """Daily Review list item: a change-set summary plus its meeting nudge count."""

    meeting_note_count: int = 0


class GraphDraftListFilters(BaseModel):
    project_id: UUID | None = None
    status: GraphChangeSetStatus | None = None
    source_note_id: UUID | None = None


class GraphDraftBatchSettingsUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {
            "enabled",
            "cadence_minutes",
            "run_at_local_time",
            "timezone_name",
            "user_id",
            "email_notifications_enabled",
            "external_context_policy",
            "external_provider_acknowledged",
            "delegated_curation",
            "delegated_curation_acknowledged",
        }
    )

    enabled: bool | SkipJsonSchema[None] = None
    cadence_minutes: int | SkipJsonSchema[None] = Field(default=None, ge=60)
    run_at_local_time: str | SkipJsonSchema[None] = None
    timezone_name: str | SkipJsonSchema[None] = None
    user_id: UUID | SkipJsonSchema[None] = None
    email_notifications_enabled: bool | SkipJsonSchema[None] = None
    notification_email: str | None = Field(default=None, max_length=254)
    external_context_policy: ExternalContextPolicy | SkipJsonSchema[None] = None
    # Consent is only ever given, never revoked through a patch: the literal
    # mirrors member onboarding's acknowledgement contract.
    external_provider_acknowledged: Literal[True] | SkipJsonSchema[None] = None
    # Project-default rows only. Any change to a value other than off (off ->
    # organize, off -> full, organize <-> full) needs the acknowledgement in the
    # same request; only turning the grant off never does.
    delegated_curation: DelegatedCurationPolicy | SkipJsonSchema[None] = None
    delegated_curation_acknowledged: Literal[True] | SkipJsonSchema[None] = None


class GraphDraftBatchRunRequest(RequestModel):
    project_id: UUID
    since: RequestTimestamp | None = None
    until: RequestTimestamp | None = None
    user_hint: str | None = None


class GraphDraftBatchRunFilters(BaseModel):
    project_id: UUID | None = None
    status: GraphDraftBatchRunStatus | None = None


class ReviewEmailTestRequest(RequestModel):
    destination_email: str = Field(min_length=3, max_length=254)
    recipient_user_id: UUID | None = None


class AssistantDecisionContextRequest(RequestModel):
    task_kind: NonBlankStr
    query: NonBlankStr
    project_id: UUID | None = None
    question_id: UUID | None = None
    dataset_id: UUID | None = None
    analysis_id: UUID | None = None
    claim_id: UUID | None = None
    visualization_id: UUID | None = None
    created_by: UUID | None = None
    since: RequestTimestamp | None = None
    until: RequestTimestamp | None = None
    limit: int = Field(default=20, ge=1, le=100)


class SessionCreate(RequestModel):
    project_id: UUID
    client_capture_id: str | None = None
    session_type: SessionType
    primary_question_id: UUID | None = None
    started_at: RequestTimestamp | None = Field(
        default=None,
        description=(
            "When the session began, for a session recorded after the fact (for "
            "example from a session suggestion). Must include a timezone offset "
            "and must not be in the future; omitted means now."
        ),
    )

    @field_validator("started_at")
    @classmethod
    def _aware_started_at(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("started_at must include a timezone offset")
        return value


class SessionUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"status"})

    status: SessionStatus | SkipJsonSchema[None] = None
    ended_at: RequestTimestamp | None = None


class SessionPromotionRequest(RequestModel):
    """Promote an operational session into a scientific session by linking a primary question."""

    primary_question_id: UUID


class SessionDatasetPromotionRequest(RequestModel):
    primary_question_id: UUID
    secondary_question_ids: list[UUID] | None = None
    commit_manifest: DatasetCommitManifestIn | None = None
    status: DatasetStatus | None = None

    @field_validator("secondary_question_ids")
    @classmethod
    def _secondary_question_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class AcquisitionOutputCreate(RequestModel):
    file_path: AcquisitionFilePathStr
    checksum: AcquisitionChecksumStr
    size_bytes: int | None = Field(default=None, ge=0)


class AnalysisCreate(OriginDeclaringRequest):
    project_id: UUID
    client_capture_id: str | None = None
    dataset_ids: list[UUID] = Field(..., min_length=1)
    method_hash: AnalysisMethodHashStr
    code_version: AnalysisCodeVersionStr
    environment_hash: AnalysisEnvironmentHashStr | None = None
    external_artifacts: list[ExternalArtifactReferenceIn] | None = None
    status: AnalysisStatus | None = None
    terminal_reason: NonBlankStr | None = None

    @field_validator("dataset_ids")
    @classmethod
    def _dataset_ids_unique(cls, value: list[UUID]) -> list[UUID]:
        return _unique_uuid_list(value) or []


class AnalysisUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"status", "external_artifacts"})

    status: AnalysisStatus | SkipJsonSchema[None] = None
    environment_hash: AnalysisEnvironmentHashStr | None = None
    external_artifacts: list[ExternalArtifactReferenceIn] | SkipJsonSchema[None] = None
    terminal_reason: NonBlankStr | None = None


class ClaimCreate(OriginDeclaringRequest):
    project_id: UUID
    statement: NonBlankStr
    confidence: ClaimConfidence
    status: ClaimStatus | None = None
    terminal_reason: NonBlankStr | None = None
    falsification_criteria: NonBlankStr | None = None
    verification_plan: NonBlankStr | None = None
    refuting_outcome: NonBlankStr | None = None
    supported_by_dataset_ids: list[UUID] | None = None
    supported_by_analysis_ids: list[UUID] | None = None
    answers_question_ids: list[UUID] | None = None
    external_citations: list[ExternalArtifactReferenceIn] | None = None

    @field_validator(
        "supported_by_dataset_ids", "supported_by_analysis_ids", "answers_question_ids"
    )
    @classmethod
    def _claim_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class ClaimUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {
            "statement",
            "confidence",
            "status",
            "supported_by_dataset_ids",
            "supported_by_analysis_ids",
            "answers_question_ids",
            "external_citations",
        }
    )

    statement: NonBlankStr | SkipJsonSchema[None] = None
    confidence: ClaimConfidence | SkipJsonSchema[None] = None
    status: ClaimStatus | SkipJsonSchema[None] = None
    terminal_reason: NonBlankStr | None = None
    falsification_criteria: NonBlankStr | None = None
    verification_plan: NonBlankStr | None = None
    refuting_outcome: NonBlankStr | None = None
    supported_by_dataset_ids: list[UUID] | SkipJsonSchema[None] = None
    supported_by_analysis_ids: list[UUID] | SkipJsonSchema[None] = None
    answers_question_ids: list[UUID] | SkipJsonSchema[None] = None
    external_citations: list[ExternalArtifactReferenceIn] | SkipJsonSchema[None] = None

    @field_validator(
        "supported_by_dataset_ids", "supported_by_analysis_ids", "answers_question_ids"
    )
    @classmethod
    def _claim_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class ClaimEdgeCreate(RequestModel):
    target_claim_id: UUID
    relation: ClaimRelation


class ClaimRead(Claim):
    """A claim plus its read-time interpretation; the derived fields are never stored."""

    effective_status: ClaimEffectiveStatus
    superseded_by_claim_id: UUID | None = None
    contested_by_claim_ids: list[UUID] = Field(default_factory=list)
    invalidated_by_node_id: UUID | None = None
    pre_registered: bool

    @classmethod
    def from_claim(cls, claim: Claim, interpretation: ClaimInterpretation) -> ClaimRead:
        return cls.model_validate(
            {
                **claim.model_dump(),
                "effective_status": interpretation.effective_status,
                "superseded_by_claim_id": interpretation.superseded_by_claim_id,
                "contested_by_claim_ids": list(interpretation.contested_by_claim_ids),
                "invalidated_by_node_id": interpretation.invalidated_by_node_id,
                "pre_registered": interpretation.pre_registered,
            }
        )


class ExplorationNodeCreate(RequestModel):
    project_id: UUID
    node_type: ExplorationNodeType
    title: NonBlankStr
    target: EntityRefIn
    status: ExplorationNodeStatus | None = None
    choice: NonBlankStr | None = None
    alternatives_considered: list[NonBlankStr] | None = None
    rationale: NonBlankStr | None = None
    evidence_refs: list[EntityRefIn] | None = None
    hypothesis: NonBlankStr | None = None
    failure_mode: NonBlankStr | None = None
    lesson: NonBlankStr | None = None
    tooling_context: NonBlankStr | None = None
    trigger: NonBlankStr | None = None
    invalidates_node_id: UUID | None = None
    invalidates_claim_id: UUID | None = None
    parent_node_ids: list[UUID] | None = None
    also_depends_on_node_ids: list[UUID] | None = None

    @field_validator("parent_node_ids", "also_depends_on_node_ids")
    @classmethod
    def _node_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class ExplorationNodeUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {
            "title",
            "status",
            "alternatives_considered",
            "evidence_refs",
            "parent_node_ids",
            "also_depends_on_node_ids",
        }
    )

    title: NonBlankStr | SkipJsonSchema[None] = None
    status: ExplorationNodeStatus | SkipJsonSchema[None] = None
    choice: NonBlankStr | None = None
    alternatives_considered: list[NonBlankStr] | SkipJsonSchema[None] = None
    rationale: NonBlankStr | None = None
    evidence_refs: list[EntityRefIn] | SkipJsonSchema[None] = None
    hypothesis: NonBlankStr | None = None
    failure_mode: NonBlankStr | None = None
    lesson: NonBlankStr | None = None
    tooling_context: NonBlankStr | None = None
    trigger: NonBlankStr | None = None
    invalidates_node_id: UUID | None = None
    invalidates_claim_id: UUID | None = None
    parent_node_ids: list[UUID] | SkipJsonSchema[None] = None
    also_depends_on_node_ids: list[UUID] | SkipJsonSchema[None] = None

    @field_validator("parent_node_ids", "also_depends_on_node_ids")
    @classmethod
    def _node_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


ExplorationNodeRead = ExplorationNode


class ProvenanceLinkStatusUpdate(RequestModel):
    status: ProvenanceLinkStatus

    @field_validator("status")
    @classmethod
    def _accept_or_reject_only(cls, value: ProvenanceLinkStatus) -> ProvenanceLinkStatus:
        if value not in {ProvenanceLinkStatus.ACCEPTED, ProvenanceLinkStatus.REJECTED}:
            raise ValueError("status must be 'accepted' or 'rejected'.")
        return value


ProvenanceLinkRead = ProvenanceLink


class GoalCreateFields(OriginDeclaringRequest):
    goal_type: GoalType
    title: GoalTitleStr
    summary: str | None = None
    status: GoalStatus | None = None
    target_date: date | None = None
    external_ref: GoalExternalRefStr | None = None
    attributes: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _attributes_match_goal_type(self) -> GoalCreateFields:
        self.attributes = validate_goal_attributes(self.goal_type, self.attributes)
        return self


class GoalLinkCreate(RequestModel):
    entity_type: EntityType
    entity_id: UUID
    relation: GoalRelation
    link_status: GoalLinkStatus | None = None
    slot: str | None = Field(default=None, max_length=120)


class GoalCreate(GoalCreateFields):
    project_id: UUID | None = None
    links: list[GoalLinkCreate] | None = None


class GoalUpdate(PatchRequestModel):
    non_nullable_fields = frozenset(
        {"goal_type", "title", "summary", "status", "attributes", "links"}
    )

    goal_type: GoalType | SkipJsonSchema[None] = None
    title: GoalTitleStr | SkipJsonSchema[None] = None
    summary: str | SkipJsonSchema[None] = None
    status: GoalStatus | SkipJsonSchema[None] = None
    target_date: date | None = None
    external_ref: GoalExternalRefStr | None = None
    attributes: dict[str, Any] | SkipJsonSchema[None] = None
    links: list[GoalLinkCreate] | SkipJsonSchema[None] = None

    @model_validator(mode="after")
    def _attributes_match_goal_type(self) -> GoalUpdate:
        if self.goal_type is not None and self.attributes is not None:
            self.attributes = validate_goal_attributes(self.goal_type, self.attributes)
        return self


class GoalLinkUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"relation", "link_status"})

    relation: GoalRelation | SkipJsonSchema[None] = None
    link_status: GoalLinkStatus | SkipJsonSchema[None] = None
    slot: str | None = Field(default=None, max_length=120)


GoalRead = Goal
GoalLinkRead = GoalLink


class DataStoreCreate(RequestModel):
    project_id: UUID | None = None
    group_id: UUID | None = None
    name: NonBlankStr = Field(max_length=DATA_STORE_NAME_MAX_LENGTH)
    kind: StoreKind
    root: NonBlankStr = Field(max_length=DATA_STORE_ROOT_MAX_LENGTH)
    capabilities: list[StoreCapability] | None = Field(
        default=None,
        max_length=len(StoreCapability),
    )
    endpoint: str | None = Field(
        default=None,
        max_length=DATA_STORE_ENDPOINT_MAX_LENGTH,
    )
    credential_ref: str | None = Field(
        default=None,
        max_length=DATA_STORE_CREDENTIAL_REF_MAX_LENGTH,
    )
    authority_grant_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_STORE_AUTHORITY_GRANT_ID_LENGTH,
    )
    is_default: bool = False

    @model_validator(mode="after")
    def _exactly_one_scope(self) -> DataStoreCreate:
        if (self.project_id is None) == (self.group_id is None):
            raise ValueError("Provide exactly one of project_id or group_id.")
        return self


DataStoreRead = DataStore


class VisualizationCreate(OriginDeclaringRequest):
    analysis_id: UUID
    viz_type: VisualizationTypeStr
    file_path: VisualizationFilePathStr
    caption: str | None = None
    related_claim_ids: list[UUID] | None = None

    @field_validator("related_claim_ids")
    @classmethod
    def _related_claim_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class VisualizationUpdate(PatchRequestModel):
    non_nullable_fields = frozenset({"viz_type", "file_path", "related_claim_ids"})

    viz_type: VisualizationTypeStr | SkipJsonSchema[None] = None
    file_path: VisualizationFilePathStr | SkipJsonSchema[None] = None
    caption: str | None = None
    related_claim_ids: list[UUID] | SkipJsonSchema[None] = None

    @field_validator("related_claim_ids")
    @classmethod
    def _related_claim_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


class EvidenceBundleUploadIntent(RequestModel):
    checksum_sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    size_bytes: int = Field(..., gt=0)
    filename: NonBlankStr
    content_type: NonBlankStr

    @field_validator("checksum_sha256")
    @classmethod
    def _normalize_checksum(cls, value: str) -> str:
        return value.lower()


class EvidenceBundleExistingDataset(RequestModel):
    kind: Literal["existing"]
    dataset_id: UUID


class EvidenceBundleCreateDataset(RequestModel):
    kind: Literal["create"]
    primary_question_id: UUID | None = None
    secondary_question_ids: list[UUID] | None = None
    commit_manifest: DatasetCommitManifestIn | None = None
    commit_hash: str | None = None
    status: DatasetStatus = DatasetStatus.STAGED
    terminal_reason: NonBlankStr | None = None

    @field_validator("secondary_question_ids")
    @classmethod
    def _secondary_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


EvidenceBundleDataset = Annotated[
    EvidenceBundleExistingDataset | EvidenceBundleCreateDataset,
    Field(discriminator="kind"),
]


class EvidenceBundleExistingAnalysis(RequestModel):
    kind: Literal["existing"]
    analysis_id: UUID


class EvidenceBundleCreateAnalysis(RequestModel):
    kind: Literal["create"]
    dataset_ids: list[UUID] | None = None
    method_hash: AnalysisMethodHashStr
    code_version: AnalysisCodeVersionStr
    environment_hash: AnalysisEnvironmentHashStr | None = None
    external_artifacts: list[ExternalArtifactReferenceIn] | None = None
    status: AnalysisStatus = AnalysisStatus.STAGED
    terminal_reason: NonBlankStr | None = None
    derive_code_provenance: bool = False

    @field_validator("dataset_ids")
    @classmethod
    def _analysis_dataset_ids_unique(
        cls,
        value: list[UUID] | None,
    ) -> list[UUID] | None:
        return _unique_uuid_list(value)


EvidenceBundleAnalysis = Annotated[
    EvidenceBundleExistingAnalysis | EvidenceBundleCreateAnalysis,
    Field(discriminator="kind"),
]


class EvidenceBundleExistingClaim(RequestModel):
    kind: Literal["existing"]
    claim_id: UUID


class EvidenceBundleCreateClaim(RequestModel):
    kind: Literal["create"]
    statement: NonBlankStr
    confidence: ClaimConfidence
    status: ClaimStatus = ClaimStatus.PROPOSED
    terminal_reason: NonBlankStr | None = None
    falsification_criteria: NonBlankStr | None = None
    verification_plan: NonBlankStr | None = None
    refuting_outcome: NonBlankStr | None = None
    supported_by_dataset_ids: list[UUID] | None = None
    supported_by_analysis_ids: list[UUID] | None = None
    answers_question_ids: list[UUID] | None = None
    external_citations: list[ExternalArtifactReferenceIn] | None = None

    @field_validator(
        "supported_by_dataset_ids",
        "supported_by_analysis_ids",
        "answers_question_ids",
    )
    @classmethod
    def _claim_link_ids_unique(cls, value: list[UUID] | None) -> list[UUID] | None:
        return _unique_uuid_list(value)


EvidenceBundleClaim = Annotated[
    EvidenceBundleExistingClaim | EvidenceBundleCreateClaim,
    Field(discriminator="kind"),
]


class EvidenceBundleExistingVisualization(RequestModel):
    kind: Literal["existing"]
    viz_id: UUID
    upload_intent: EvidenceBundleUploadIntent | None = None


class EvidenceBundleCreateVisualization(RequestModel):
    kind: Literal["create"]
    analysis_id: UUID | None = None
    viz_type: VisualizationTypeStr
    file_path: VisualizationFilePathStr
    caption: str | None = None
    related_claim_ids: list[UUID] | None = None
    upload_intent: EvidenceBundleUploadIntent | None = None

    @field_validator("related_claim_ids")
    @classmethod
    def _bundle_claim_ids_unique(
        cls,
        value: list[UUID] | None,
    ) -> list[UUID] | None:
        return _unique_uuid_list(value)


EvidenceBundleVisualization = Annotated[
    EvidenceBundleExistingVisualization | EvidenceBundleCreateVisualization,
    Field(discriminator="kind"),
]


class EvidenceBundleExistingSourceNote(RequestModel):
    kind: Literal["existing"]
    note_id: UUID


class EvidenceBundleCreateSourceNote(RequestModel):
    kind: Literal["create"]
    raw_content: NonBlankStr
    transcribed_text: str | None = None
    targets: list[EntityRefIn] | None = None
    metadata: dict[str, NoteMetadataScalar] | None = None
    status: NoteStatus = NoteStatus.STAGED

    @field_validator("metadata")
    @classmethod
    def _bundle_note_metadata_normalized(
        cls,
        value: dict[str, NoteMetadataScalar] | None,
    ) -> dict[str, str] | None:
        return _normalize_note_metadata_for_request(value)


EvidenceBundleSourceNote = Annotated[
    EvidenceBundleExistingSourceNote | EvidenceBundleCreateSourceNote,
    Field(discriminator="kind"),
]


class EvidenceBundleRequest(OriginDeclaringRequest):
    project_id: UUID
    primary_question_id: UUID | None = None
    dataset: EvidenceBundleDataset | SkipJsonSchema[None] = None
    analysis: EvidenceBundleAnalysis | SkipJsonSchema[None] = None
    claim: EvidenceBundleClaim | SkipJsonSchema[None] = None
    visualization: EvidenceBundleVisualization | SkipJsonSchema[None] = None
    source_note: EvidenceBundleSourceNote | SkipJsonSchema[None] = None
    dry_run: bool = True
    idempotency_key: Annotated[
        str,
        Field(min_length=1, max_length=200),
        AfterValidator(_non_blank_string),
    ] | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_null_components(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        for field_name in ("dataset", "analysis", "claim", "visualization", "source_note"):
            if field_name in value and value[field_name] is None:
                raise ValueError(f"{field_name} must be omitted rather than null")
        return value

    @model_validator(mode="after")
    def _validate_bundle_boundary(self) -> EvidenceBundleRequest:
        if not any(
            component is not None
            for component in (
                self.dataset,
                self.analysis,
                self.claim,
                self.visualization,
                self.source_note,
            )
        ):
            raise ValueError("At least one evidence-bundle component is required.")
        if not self.dry_run and self.idempotency_key is None:
            raise ValueError("idempotency_key is required when dry_run is false.")
        return self


class EvidenceBundleComponentIds(BaseModel):
    dataset_id: UUID | None = None
    analysis_id: UUID | None = None
    claim_id: UUID | None = None
    visualization_id: UUID | None = None
    source_note_id: UUID | None = None


class EvidenceBundlePlanStep(BaseModel):
    action: Literal["create", "reuse"]
    entity_type: Literal["dataset", "analysis", "claim", "visualization", "source_note"]
    entity_id: UUID | None = None
    reason: str | None = None
    details: dict[str, Any] | None = None


class EvidenceBundleResultRead(BaseModel):
    outcome: Literal["preview", "created", "reused"]
    dry_run: bool
    project_id: UUID
    idempotency_key: str | None = None
    component_ids: EvidenceBundleComponentIds
    plan: list[EvidenceBundlePlanStep]
    warnings: list[str] = Field(default_factory=list)


ProjectGraphView = Literal["evidence", "questions", "full"]


class ProjectGraphNode(BaseModel):
    id: str
    entity_type: str
    entity_id: str
    label: str
    detail: str | None = None
    status: str | None = None
    route: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ProjectGraphEdge(BaseModel):
    id: str
    source: str
    target: str
    label: str
    relationship: str


class ProjectGraphRead(BaseModel):
    project_id: UUID
    view: ProjectGraphView
    nodes: list[ProjectGraphNode]
    edges: list[ProjectGraphEdge]


PersistedGraphEntityType = Literal[
    "question",
    "session",
    "note",
    "dataset",
    "analysis",
    "claim",
    "exploration_node",
    "visualization",
    "goal",
]
GraphEntityType = Literal[
    "question",
    "session",
    "note",
    "dataset",
    "analysis",
    "claim",
    "exploration_node",
    "external_artifact",
    "visualization",
    "goal",
]
GraphTraversalDirection = Literal["incoming", "outgoing", "both"]


class GraphNodeSummary(BaseModel):
    id: str
    entity_type: GraphEntityType
    entity_id: str
    label: str
    detail: str | None = None
    status: str | None = None
    route: str | None = None
    updated_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class GraphEntityCount(BaseModel):
    total: int = Field(..., ge=0)
    by_status: dict[str, int] = Field(default_factory=dict)


class GraphProjectSummary(BaseModel):
    project_id: UUID
    name: str
    description: str
    status: ProjectStatus
    updated_at: datetime


class GraphOverviewRead(BaseModel):
    project: GraphProjectSummary
    counts: dict[PersistedGraphEntityType, GraphEntityCount]
    open_goals: list[GraphNodeSummary] = Field(default_factory=list)
    open_questions: list[GraphNodeSummary] = Field(default_factory=list)
    recent_nodes: list[GraphNodeSummary] = Field(default_factory=list)
    # Required, not defaulted: a missing derivation must fail loud.
    coverage: ProjectCoverageSummary


class GraphSearchHit(BaseModel):
    node: GraphNodeSummary
    snippet: str
    match_reasons: list[str]


class GraphSearchRead(BaseModel):
    project_id: UUID
    query: str
    items: list[GraphSearchHit] = Field(default_factory=list)
    limit: int = Field(..., ge=1, le=100)
    offset: int = Field(..., ge=0)
    has_more: bool = False
    next_offset: int | None = Field(default=None, ge=0)


class GraphRelationshipSemantics(BaseModel):
    kind: Literal["direct", "qualified"]
    direction: Literal["source_to_target", "target_to_source"]
    predicate_iri: str | None = None
    class_iri: str | None = None
    concept_iris: list[str] = Field(default_factory=list)
    additional_concept_schemes: list[str] = Field(default_factory=list)
    classification_predicate_iri: str | None = None


class GraphNeighborhoodEdge(ProjectGraphEdge):
    semantics: GraphRelationshipSemantics


class GraphTraversalTruncation(BaseModel):
    truncated: bool
    node_limit_reached: bool
    edge_limit_reached: bool
    expansion_stopped: bool


class GraphNeighborhoodRead(BaseModel):
    project_id: UUID
    direction: GraphTraversalDirection
    requested_depth: int = Field(..., ge=1, le=2)
    reached_depth: int = Field(..., ge=0, le=2)
    anchor: GraphNodeSummary
    anchor_content: str | None = None
    anchor_content_truncated: bool = False
    nodes: list[GraphNodeSummary] = Field(default_factory=list)
    edges: list[GraphNeighborhoodEdge] = Field(default_factory=list)
    truncation: GraphTraversalTruncation



class SearchResults(BaseModel):
    questions: list[Question] = Field(default_factory=list)
    notes: list[Note] = Field(default_factory=list)


class PortfolioProjectOwner(BaseModel):
    user_id: UUID
    username: str | None = None


class PortfolioTriageFlag(BaseModel):
    key: Literal[
        "stale_project",
        "unanswered_questions",
        "datasets_without_analyses",
        "analyses_without_claims",
        "unreviewed_claims",
        "unreviewed_captures",
        "overdue_goals",
    ]
    label: str
    count: int = Field(..., ge=0)
    severity: Literal["info", "warning", "critical"] = "warning"


class PortfolioProjectSummary(BaseModel):
    project_id: UUID
    name: str
    status: ProjectStatus
    open_question_count: int = Field(..., ge=0)
    draft_dataset_count: int = Field(..., ge=0)
    committed_dataset_count: int = Field(..., ge=0)
    staged_analysis_count: int = Field(..., ge=0)
    unreviewed_claim_count: int = Field(..., ge=0)
    unreviewed_capture_count: int = Field(..., ge=0)
    last_activity_at: datetime | None = None
    owners: list[PortfolioProjectOwner] = Field(default_factory=list)
    triage_flags: list[PortfolioTriageFlag] = Field(default_factory=list)


class PortfolioProjectGroupSummary(BaseModel):
    project_group: ProjectGroup | None = None
    project_count: int = Field(..., ge=0)
    projects: list[PortfolioProjectSummary] = Field(default_factory=list)


class AnalysisCommitRequest(RequestModel):
    environment_hash: AnalysisEnvironmentHashStr | None = None
    external_artifacts: list[ExternalArtifactReferenceIn] | None = None
    claims: list[ClaimInputIn] | None = None
    visualizations: list[VisualizationInputIn] | None = None


class AnalysisCommitResult(BaseModel):
    analysis: Analysis
    claims: list[Claim]
    visualizations: list[Visualization]
