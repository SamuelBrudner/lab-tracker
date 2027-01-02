"""Top-level SQLAlchemy repository composed from focused domain modules."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from hashlib import blake2b
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session as OrmSession

from lab_tracker.coverage_query import project_coverage_summary
from lab_tracker.db_models import (
    AnalysisModel,
    ClaimAnalysisModel,
    ClaimDatasetModel,
    ClaimEdgeModel,
    ClaimModel,
    DatasetModel,
    ExperimentModel,
    ExplorationNodeModel,
    NoteModel,
    QuestionModel,
    SessionModel,
    UserModel,
    VisualizationModel,
)
from lab_tracker.db_types import ensure_uuid
from lab_tracker.draft_quality import DraftQualityRow
from lab_tracker.errors import NotFoundError
from lab_tracker.models import (
    AcquisitionOutput,
    Analysis,
    Claim,
    ClaimEdge,
    Dataset,
    DatasetFile,
    EntityVersion,
    Experiment,
    ExplorationNode,
    Goal,
    GoalLink,
    GraphChangeSet,
    GraphDraftBatchRun,
    GraphDraftBatchSettings,
    GroupMembership,
    Note,
    OwnershipReassignment,
    Project,
    ProjectCoverageSummary,
    ProjectGroup,
    ProjectMembership,
    ProvenanceLink,
    Question,
    QuestionRefactor,
    RecordExportEvent,
    RecordExportRecords,
    Session,
    SupervisionEdge,
    UsageEvent,
    Visualization,
)
from lab_tracker.reference_registry import BlockingReference, DeletableEntity
from lab_tracker.sqlalchemy_mappers import (
    claim_edge_from_model,
    experiment_from_model,
    session_from_model,
)

from .analyses import (
    SQLAlchemyAnalysisRepository,
    SQLAlchemyClaimEdgeRepository,
    SQLAlchemyClaimRepository,
    SQLAlchemyVisualizationRepository,
)
from .collections import SQLAlchemyAcquisitionCollectionRepository
from .common import apply_pagination, substring_pattern, uuid_values
from .core import (
    SQLAlchemyGroupMembershipRepository,
    SQLAlchemyProjectGroupRepository,
    SQLAlchemyProjectMembershipRepository,
    SQLAlchemyProjectRepository,
    SQLAlchemyQuestionRefactorRepository,
    SQLAlchemyQuestionRepository,
)
from .data_stores import SQLAlchemyDataStoreRepository
from .datasets import SQLAlchemyDatasetRepository
from .evidence_bundles import SQLAlchemyEvidenceBundleRepository
from .experiments import SQLAlchemyExperimentRepository
from .exploration import SQLAlchemyExplorationNodeRepository
from .goals import SQLAlchemyGoalRepository
from .graph_batches import (
    SQLAlchemyGraphDraftBatchRunRepository,
    SQLAlchemyGraphDraftBatchSettingsRepository,
    SQLAlchemyReviewEmailOutboxRepository,
)
from .graph_drafts import SQLAlchemyGraphChangeSetRepository
from .notes import SQLAlchemyNoteRepository
from .ownership import (
    SQLAlchemyOwnershipReassignmentRepository,
    SQLAlchemyRecordExportEventRepository,
)
from .provenance_links import SQLAlchemyProvenanceLinkRepository
from .references import find_blocking_references, remove_unaccepted_provenance_links
from .sessions import SQLAlchemyAcquisitionOutputRepository, SQLAlchemySessionRepository
from .supervision import SQLAlchemySupervisionEdgeRepository
from .usage import (
    SQLAlchemyUsageEventRepository,
    SQLAlchemyUsageEventRollupRepository,
    rollup_usage_events_before,
    summarize_usage_events,
)
from .versions import SQLAlchemyEntityVersionRepository

if TYPE_CHECKING:
    from lab_tracker.schemas import GraphSearchHit

_QUESTION_DAG_LOCK_DOMAIN = b"lab-tracker:question-dag:v1\0"
_SESSION_ACQUISITION_LOCK_DOMAIN = b"lab-tracker:session-acquisition:v1\0"
_EXPERIMENT_UPDATE_LOCK_DOMAIN = b"lab-tracker:experiment-update:v1\0"
_DATASET_FILE_PROJECT_LOCK_DOMAIN = b"lab-tracker:dataset-file-project:v1\0"
_DATASET_FILE_DATASET_LOCK_DOMAIN = b"lab-tracker:dataset-file-dataset:v1\0"
_GRAPH_DRAFT_SETTINGS_LOCK_DOMAIN = b"lab-tracker:graph-draft-settings:v1\0"
_GRAPH_DRAFT_REVIEWER_LOCK_DOMAIN = b"lab-tracker:graph-draft-reviewer:v1\0"


def _scoped_advisory_lock_key(domain: bytes, entity_id: UUID) -> int:
    """Return a stable, domain-separated signed bigint lock key.

    PostgreSQL advisory locks accept a signed 64-bit integer. Hashing all 128
    UUID bits avoids coupling lock identity to a collision-prone UUID prefix,
    while the domain prefix keeps this lock namespace separate from future
    advisory-lock uses.
    """

    digest = blake2b(domain + entity_id.bytes, digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _project_question_dag_lock_key(project_id: UUID) -> int:
    return _scoped_advisory_lock_key(_QUESTION_DAG_LOCK_DOMAIN, project_id)


def _session_acquisition_lock_key(session_id: UUID) -> int:
    return _scoped_advisory_lock_key(_SESSION_ACQUISITION_LOCK_DOMAIN, session_id)


def _experiment_update_lock_key(experiment_id: UUID) -> int:
    return _scoped_advisory_lock_key(_EXPERIMENT_UPDATE_LOCK_DOMAIN, experiment_id)


def _dataset_file_project_lock_key(project_id: UUID) -> int:
    return _scoped_advisory_lock_key(_DATASET_FILE_PROJECT_LOCK_DOMAIN, project_id)


def _dataset_file_dataset_lock_key(dataset_id: UUID) -> int:
    return _scoped_advisory_lock_key(_DATASET_FILE_DATASET_LOCK_DOMAIN, dataset_id)


def _graph_draft_settings_lock_key(project_id: UUID) -> int:
    return _scoped_advisory_lock_key(_GRAPH_DRAFT_SETTINGS_LOCK_DOMAIN, project_id)


def _graph_draft_reviewer_lock_key(
    project_id: UUID,
    *,
    review_assignee_user_id: UUID | None,
    review_assignee: str | None,
) -> int:
    if review_assignee_user_id is not None:
        reviewer_key = f"user:{review_assignee_user_id}"
    elif review_assignee is not None:
        reviewer_key = f"legacy:{review_assignee}"
    else:
        reviewer_key = "legacy:unassigned"
    digest = blake2b(
        _GRAPH_DRAFT_REVIEWER_LOCK_DOMAIN + project_id.bytes + b"\0" + reviewer_key.encode("utf-8"),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


class SQLAlchemyLabTrackerRepository:
    """Repository scaffold backed by a SQLAlchemy ORM session."""

    def __init__(self, session: OrmSession) -> None:
        self._session = session
        self.projects = SQLAlchemyProjectRepository(session)
        self.project_groups = SQLAlchemyProjectGroupRepository(session)
        self.project_memberships = SQLAlchemyProjectMembershipRepository(session)
        self.group_memberships = SQLAlchemyGroupMembershipRepository(session)
        self.supervision_edges = SQLAlchemySupervisionEdgeRepository(session)
        self.ownership_reassignments = SQLAlchemyOwnershipReassignmentRepository(session)
        self.record_export_events = SQLAlchemyRecordExportEventRepository(session)
        self.usage_events = SQLAlchemyUsageEventRepository(session)
        self.usage_event_rollups = SQLAlchemyUsageEventRollupRepository(session)
        self.questions = SQLAlchemyQuestionRepository(session)
        self.question_refactors = SQLAlchemyQuestionRefactorRepository(session)
        self.experiments = SQLAlchemyExperimentRepository(session)
        self.datasets = SQLAlchemyDatasetRepository(session)
        self.notes = SQLAlchemyNoteRepository(session)
        self.sessions = SQLAlchemySessionRepository(session)
        self.acquisition_outputs = SQLAlchemyAcquisitionOutputRepository(session)
        self.acquisition_collections = SQLAlchemyAcquisitionCollectionRepository(
            session
        )
        self.analyses = SQLAlchemyAnalysisRepository(session)
        self.claims = SQLAlchemyClaimRepository(session)
        self.claim_edges = SQLAlchemyClaimEdgeRepository(session)
        self.exploration_nodes = SQLAlchemyExplorationNodeRepository(session)
        self.provenance_links = SQLAlchemyProvenanceLinkRepository(session)
        self.entity_versions = SQLAlchemyEntityVersionRepository(session)
        self.goals = SQLAlchemyGoalRepository(session)
        self.data_stores = SQLAlchemyDataStoreRepository(session)
        self.evidence_bundles = SQLAlchemyEvidenceBundleRepository(session)
        self.visualizations = SQLAlchemyVisualizationRepository(session)
        self.graph_change_sets = SQLAlchemyGraphChangeSetRepository(session)
        self.graph_draft_batch_settings = SQLAlchemyGraphDraftBatchSettingsRepository(session)
        self.graph_draft_batch_runs = SQLAlchemyGraphDraftBatchRunRepository(session)
        self.review_email_outbox = SQLAlchemyReviewEmailOutboxRepository(session)

    def commit(self) -> None:
        self._session.commit()

    def rollback(self) -> None:
        self._session.rollback()

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Use a nested SQL transaction for an expected recoverable failure."""

        bind = self._session.get_bind()
        if bind.dialect.name == "sqlite":
            connection = self._session.connection()
            driver_connection = connection.connection.driver_connection
            # Python's sqlite3 driver uses legacy transaction control: a
            # SAVEPOINT issued before a real BEGIN becomes its own transaction,
            # so RELEASE would make the isolated insert durable too early.
            # Establish the outer DBAPI transaction explicitly when needed.
            if not bool(getattr(driver_connection, "in_transaction", True)):
                connection.exec_driver_sql("BEGIN")
        with self._session.begin_nested():
            yield

    def user_role(self, user_id: UUID) -> str | None:
        return self._session.scalar(select(UserModel.role).where(UserModel.user_id == user_id))

    def user_exists(self, user_id: UUID) -> bool:
        return self._session.get(UserModel, str(user_id)) is not None

    def fetch_questions(self, question_ids: list[UUID]) -> list[Question]:
        self._session.flush()
        if not question_ids:
            return []
        rows = list(
            self._session.scalars(
                select(QuestionModel).where(
                    QuestionModel.question_id.in_(
                        [str(question_id) for question_id in question_ids]
                    )
                )
            )
        )
        by_id = {
            question.question_id: question for question in self.questions.questions_from_rows(rows)
        }
        return [by_id[question_id] for question_id in question_ids if question_id in by_id]

    def fetch_notes(self, note_ids: list[UUID]) -> list[Note]:
        self._session.flush()
        if not note_ids:
            return []
        rows = list(
            self._session.scalars(
                select(NoteModel).where(
                    NoteModel.note_id.in_([str(note_id) for note_id in note_ids])
                )
            )
        )
        by_id = {note.note_id: note for note in self.notes.notes_from_rows(rows)}
        return [by_id[note_id] for note_id in note_ids if note_id in by_id]

    def lock_project_question_dag(self, project_id: UUID) -> None:
        """Hold the project's question-DAG lock until transaction completion.

        SQLite remains a supported single-process development backend, where
        this deliberately has no effect. PostgreSQL waits transactionally,
        then expires ORM state so reads after a wait observe the winning
        transaction before validating a proposed graph mutation.
        """

        if self._session.get_bind().dialect.name != "postgresql":
            return
        self._session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": _project_question_dag_lock_key(project_id)},
        )
        self._session.expire_all()

    def lock_project_references(self, project_id: UUID) -> None:
        """Serialize reference guards and reference-adding writes for one project.

        Delete guards (``lab_tracker.reference_registry``) and the writers that
        the registry lists as lock-takers (claims, analyses, claim edges,
        exploration nodes) read and write under this lock, so such a
        concurrent create can neither slip a new referrer past a delete's
        guard nor commit a claim-edge cycle.

        This *is* the project question-DAG lock (PostgreSQL advisory key): one
        project graph lock keeps question-DAG edits, graph commits and
        reference guards free of lock-order inversions between two
        project-level keys. Take it before Session, Experiment and
        Dataset/file locks. SQLite, where the DAG lock is a no-op, first takes
        its coarse database write fence, so later guard reads observe the
        newest commit and no other writer can commit until this one ends.
        """

        self._session.flush()
        is_sqlite = self._session.get_bind().dialect.name == "sqlite"
        if is_sqlite:
            self._session.execute(
                text("UPDATE projects SET project_id = project_id WHERE project_id = :project_id"),
                {"project_id": str(project_id)},
            )
        self.lock_project_question_dag(project_id)
        if is_sqlite:
            self._session.expire_all()

    def find_blocking_references(
        self,
        entity: DeletableEntity,
        entity_id: UUID,
        *,
        project_id: UUID,
    ) -> list[BlockingReference]:
        return find_blocking_references(
            self._session,
            entity,
            entity_id,
            project_id=project_id,
        )

    def remove_unaccepted_provenance_links(
        self,
        entity: DeletableEntity,
        entity_ids: Iterable[UUID],
    ) -> None:
        remove_unaccepted_provenance_links(self._session, entity, entity_ids)

    def lock_graph_draft_batch_reviewer(
        self,
        project_id: UUID,
        *,
        review_assignee_user_id: UUID | None = None,
        review_assignee: str | None = None,
    ) -> None:
        """Serialize reviewer-note reservation until transaction completion.

        PostgreSQL uses a reviewer-scoped transaction advisory lock. SQLite is
        a single-writer local backend, so a harmless project-row update obtains
        its coarse write fence before any reservation reads.
        """

        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            self._session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {
                    "lock_key": _graph_draft_reviewer_lock_key(
                        project_id,
                        review_assignee_user_id=review_assignee_user_id,
                        review_assignee=review_assignee,
                    )
                },
            )
        elif dialect == "sqlite":
            self._session.execute(
                text("UPDATE projects SET project_id = project_id WHERE project_id = :project_id"),
                {"project_id": str(project_id)},
            )
        self._session.expire_all()

    def lock_graph_draft_batch_settings(self, project_id: UUID) -> None:
        """Serialize lazy creation of one project's shared settings row."""

        dialect = self._session.get_bind().dialect.name
        if dialect == "postgresql":
            self._session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": _graph_draft_settings_lock_key(project_id)},
            )
        elif dialect == "sqlite":
            self._session.execute(
                text("UPDATE projects SET project_id = project_id WHERE project_id = :project_id"),
                {"project_id": str(project_id)},
            )
        self._session.expire_all()

    def _reserve_sqlite_writer(self) -> None:
        """Read lifecycle and membership state only after competing saves finish.

        With legacy pysqlite transaction control, a SELECT alone does not
        reserve the writer slot. Even an UPDATE matching no rows reserves it
        until commit. Reload any objects read while checking access earlier.
        """

        self._session.flush()
        self._session.execute(text("UPDATE projects SET project_id = project_id WHERE 0"))
        self._session.expire_all()

    def lock_session_acquisition_state(self, session_id: UUID) -> None:
        """Hold one Session's acquisition-state lock until transaction completion.

        This is the first lock acquired by collection capture and Experiment
        Session-membership commands. Those commands lock exactly one Session;
        future multi-Session commands must acquire these locks in sorted UUID
        order before Experiment or Dataset/file locks.

        Both backends refresh loaded state after waiting for another writer.
        """

        dialect = self._session.get_bind().dialect.name
        if dialect == "sqlite":
            self._reserve_sqlite_writer()
        if dialect != "postgresql":
            return
        self._session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": _session_acquisition_lock_key(session_id)},
        )
        self._session.expire_all()

    def lock_experiment_updates(self, experiment_ids: Iterable[UUID]) -> None:
        """Hold Experiment mutation locks in canonical order until commit.

        Commands that also need a Session acquisition-state lock acquire that
        Session lock first. Experiment IDs are then de-duplicated and sorted;
        Dataset/file locks, when needed, come last.
        """

        ordered_experiment_ids = sorted(set(experiment_ids), key=str)
        if not ordered_experiment_ids:
            return
        dialect = self._session.get_bind().dialect.name
        if dialect == "sqlite":
            self._reserve_sqlite_writer()
        if dialect != "postgresql":
            return
        for experiment_id in ordered_experiment_ids:
            self._session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": _experiment_update_lock_key(experiment_id)},
            )
        self._session.expire_all()

    def _lock_dataset_file_scopes(
        self,
        locks: tuple[tuple[int, bool], ...],
    ) -> None:
        """Acquire a canonical dataset-file lock plan for this transaction."""

        if self._session.get_bind().dialect.name != "postgresql":
            return
        for lock_key, shared in locks:
            statement = (
                text("SELECT pg_advisory_xact_lock_shared(:lock_key)")
                if shared
                else text("SELECT pg_advisory_xact_lock(:lock_key)")
            )
            self._session.execute(statement, {"lock_key": lock_key})
        # A lock wait may have outlived rows already loaded into this identity
        # map. Force every post-lock validation to observe the winning commit.
        self._session.expire_all()

    def lock_dataset_file_mutation(
        self,
        project_id: UUID,
        dataset_id: UUID,
    ) -> None:
        """Let file writes coexist while excluding dataset/project deletion."""

        self._lock_dataset_file_scopes(
            (
                (_dataset_file_project_lock_key(project_id), True),
                (_dataset_file_dataset_lock_key(dataset_id), True),
            )
        )

    def lock_dataset_deletion(
        self,
        project_id: UUID,
        dataset_id: UUID,
    ) -> None:
        """Exclude file writes for one dataset without blocking sibling datasets."""

        self.lock_dataset_updates(project_id, (dataset_id,))

    def lock_dataset_updates(
        self,
        project_id: UUID,
        dataset_ids: Iterable[UUID],
    ) -> None:
        """Lock a project's dataset snapshots in canonical UUID order.

        Full-snapshot dataset writes exclude file writes to each affected
        dataset, but retain a shared project scope so sibling datasets remain
        concurrent and project deletion waits. Graph commits pass every update
        target together so reverse D1/D2 operation order cannot deadlock.
        """

        ordered_dataset_ids = sorted(set(dataset_ids), key=str)
        if not ordered_dataset_ids:
            return
        if self._session.get_bind().dialect.name == "sqlite":
            self._reserve_sqlite_writer()
            return
        self._lock_dataset_file_scopes(
            (
                (_dataset_file_project_lock_key(project_id), True),
                *(
                    (_dataset_file_dataset_lock_key(locked_dataset_id), False)
                    for locked_dataset_id in ordered_dataset_ids
                ),
            )
        )

    def lock_project_deletion_guard(self, project_id: UUID) -> None:
        """Keep project-scoped graph rows alive while a command locks them."""

        self._lock_dataset_file_scopes(((_dataset_file_project_lock_key(project_id), True),))

    def lock_project_deletion(self, project_id: UUID) -> None:
        """Exclude every dataset-file write below one project."""

        self._lock_dataset_file_scopes(((_dataset_file_project_lock_key(project_id), False),))

    def list_dataset_files(self, dataset_id: UUID) -> list[DatasetFile]:
        return self.datasets.list_file_entities(dataset_id)

    def list_dataset_note_target_ids(self, dataset_id: UUID) -> list[UUID]:
        return self.datasets.list_note_target_ids(dataset_id)

    def query_projects(
        self,
        *,
        group_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        created_by: str | None = None,
        client_capture_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[Project], int]:
        return self.projects.query(
            group_id=group_id,
            project_ids=project_ids,
            status=status,
            created_by=created_by,
            client_capture_id=client_capture_id,
            limit=limit,
            offset=offset,
        )

    def query_project_groups(
        self,
        *,
        kind: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[ProjectGroup], int]:
        return self.project_groups.query(kind=kind, limit=limit, offset=offset)

    def query_project_memberships(
        self,
        *,
        project_id: UUID | None = None,
        user_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[ProjectMembership], int]:
        return self.project_memberships.query(
            project_id=project_id,
            user_id=user_id,
            limit=limit,
            offset=offset,
        )

    def get_project_membership(
        self,
        *,
        project_id: UUID,
        user_id: UUID,
    ) -> ProjectMembership | None:
        return self.project_memberships.get_by_project_user(
            project_id=project_id,
            user_id=user_id,
        )

    def lock_project_owner_memberships(self, project_id: UUID) -> None:
        self.project_memberships.lock_project_owners(project_id)

    def query_group_memberships(
        self,
        *,
        group_id: UUID | None = None,
        user_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[GroupMembership], int]:
        return self.group_memberships.query(
            group_id=group_id,
            user_id=user_id,
            limit=limit,
            offset=offset,
        )

    def get_group_membership(
        self,
        *,
        group_id: UUID,
        user_id: UUID,
    ) -> GroupMembership | None:
        return self.group_memberships.get_by_group_user(
            group_id=group_id,
            user_id=user_id,
        )

    def lock_group_owner_memberships(self, group_id: UUID) -> None:
        self.group_memberships.lock_group_owners(group_id)

    def query_supervision_edges(
        self,
        *,
        supervisor_user_id: UUID | None = None,
        supervisee_user_id: UUID | None = None,
        supervisee_user_ids: set[UUID] | None = None,
        active_only: bool = False,
        as_of: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[SupervisionEdge], int]:
        return self.supervision_edges.query(
            supervisor_user_id=supervisor_user_id,
            supervisee_user_id=supervisee_user_id,
            supervisee_user_ids=supervisee_user_ids,
            active_only=active_only,
            as_of=as_of,
            limit=limit,
            offset=offset,
        )

    def query_ownership_reassignments(
        self,
        *,
        from_user_id: UUID | None = None,
        to_user_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[OwnershipReassignment], int]:
        return self.ownership_reassignments.query(
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            limit=limit,
            offset=offset,
        )

    def reassign_ownership(
        self,
        *,
        reassignment_id: UUID,
        from_user_id: UUID,
        to_user_id: UUID,
        reason: str,
        created_by: str | None,
        created_by_user_id: UUID | None,
        created_at: datetime,
    ) -> OwnershipReassignment:
        return self.ownership_reassignments.reassign(
            reassignment_id=reassignment_id,
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            reason=reason,
            created_by=created_by,
            created_by_user_id=created_by_user_id,
            created_at=created_at,
        )

    def query_record_export_events(
        self,
        *,
        user_id: UUID | None = None,
        group_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[RecordExportEvent], int]:
        return self.record_export_events.query(
            user_id=user_id,
            group_id=group_id,
            limit=limit,
            offset=offset,
        )

    def query_usage_events(
        self,
        *,
        project_id: UUID | None = None,
        verb: str | None = None,
        resource_type: str | None = None,
        surface: str | None = None,
        outcome: str | None = None,
        occurred_before: datetime | None = None,
        occurred_on_or_after: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[UsageEvent], int]:
        return self.usage_events.query(
            project_id=project_id,
            verb=verb,
            resource_type=resource_type,
            surface=surface,
            outcome=outcome,
            occurred_before=occurred_before,
            occurred_on_or_after=occurred_on_or_after,
            limit=limit,
            offset=offset,
        )

    def page_usage_events(
        self,
        *,
        project_id: UUID | None = None,
        verb: str | None = None,
        resource_type: str | None = None,
        surface: str | None = None,
        outcome: str | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int,
    ) -> list[UsageEvent]:
        return self.usage_events.query_page(
            project_id=project_id,
            verb=verb,
            resource_type=resource_type,
            surface=surface,
            outcome=outcome,
            after=after,
            limit=limit,
        )

    def usage_event_summary(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, object]]:
        self._session.flush()
        return summarize_usage_events(self._session, start=start, end=end)

    def rollup_usage_events_before(self, cutoff: datetime) -> int:
        self._session.flush()
        return rollup_usage_events_before(self._session, cutoff)

    def records_attributed_to_user(
        self,
        *,
        user_id: UUID,
        project_ids: set[UUID] | None = None,
    ) -> RecordExportRecords:
        self._session.flush()
        if project_ids is not None and not project_ids:
            return RecordExportRecords()
        project_filter = [str(project_id) for project_id in project_ids or set()]
        experiment_rows = self._session.scalars(
            self._attributed_record_statement(
                ExperimentModel,
                created_by_column=ExperimentModel.created_by,
                user_id_column=ExperimentModel.created_by_user_id,
                user_id=user_id,
                project_filter=project_filter,
            ).order_by(ExperimentModel.created_at, ExperimentModel.experiment_id)
        ).all()
        question_rows = list(
            self._session.scalars(
                self._attributed_record_statement(
                    QuestionModel,
                    created_by_column=QuestionModel.created_by,
                    user_id_column=QuestionModel.created_by_user_id,
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(QuestionModel.created_at, QuestionModel.question_id)
            )
        )
        dataset_rows = list(
            self._session.scalars(
                self._attributed_record_statement(
                    DatasetModel,
                    created_by_column=DatasetModel.created_by,
                    user_id_column=DatasetModel.created_by_user_id,
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(DatasetModel.created_at, DatasetModel.dataset_id)
            )
        )
        note_rows = list(
            self._session.scalars(
                self._attributed_record_statement(
                    NoteModel,
                    created_by_column=NoteModel.created_by,
                    user_id_column=NoteModel.created_by_user_id,
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(NoteModel.created_at, NoteModel.note_id)
            )
        )
        session_rows = list(
            self._session.scalars(
                self._attributed_record_statement(
                    SessionModel,
                    created_by_column=SessionModel.created_by,
                    user_id_column=SessionModel.created_by_user_id,
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(SessionModel.started_at, SessionModel.session_id)
            )
        )
        analysis_rows = list(
            self._session.scalars(
                self._attributed_record_statement(
                    AnalysisModel,
                    created_by_column=AnalysisModel.executed_by,
                    user_id_column=AnalysisModel.executed_by_user_id,
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(AnalysisModel.created_at, AnalysisModel.analysis_id)
            )
        )
        claim_rows = list(
            self._session.scalars(
                self._attributed_claim_statement(
                    user_id=user_id,
                    project_filter=project_filter,
                )
            )
        )
        visualization_rows = list(
            self._session.scalars(
                self._attributed_visualization_statement(
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(VisualizationModel.created_at, VisualizationModel.viz_id)
            )
        )
        exploration_node_rows = list(
            self._session.scalars(
                self._attributed_record_statement(
                    ExplorationNodeModel,
                    created_by_column=ExplorationNodeModel.created_by,
                    user_id_column=ExplorationNodeModel.created_by_user_id,
                    user_id=user_id,
                    project_filter=project_filter,
                ).order_by(ExplorationNodeModel.created_at, ExplorationNodeModel.node_id)
            )
        )
        claims = self.claims.claims_from_rows(claim_rows)
        claim_ids = {claim.claim_id for claim in claims}
        claim_edges = self._claim_edges_for_user_export(
            claim_ids,
            user_id=user_id,
            project_filter=project_filter,
        )
        return RecordExportRecords(
            experiments=[experiment_from_model(row) for row in experiment_rows],
            questions=self.questions.questions_from_rows(question_rows),
            datasets=self.datasets.datasets_from_rows(dataset_rows),
            sessions=[session_from_model(row) for row in session_rows],
            notes=self.notes.notes_from_rows(note_rows),
            analyses=self.analyses.analyses_from_rows(analysis_rows),
            claims=claims,
            claim_edges=claim_edges,
            exploration_nodes=self.exploration_nodes.nodes_from_rows(exploration_node_rows),
            visualizations=self.visualizations.visualizations_from_rows(visualization_rows),
        )

    def _attributed_record_statement(
        self,
        model_type,
        *,
        created_by_column,
        user_id_column,
        user_id: UUID,
        project_filter: list[str],
    ):
        stmt = select(model_type).where(
            self._attribution_predicate(
                created_by_column=created_by_column,
                user_id_column=user_id_column,
                user_id=user_id,
            )
        )
        if project_filter:
            stmt = stmt.where(model_type.project_id.in_(project_filter))
        return stmt

    def _attributed_claim_statement(
        self,
        *,
        user_id: UUID,
        project_filter: list[str],
    ):
        dataset_claim_ids = (
            select(ClaimDatasetModel.claim_id)
            .join(DatasetModel, DatasetModel.dataset_id == ClaimDatasetModel.dataset_id)
            .where(
                self._attribution_predicate(
                    created_by_column=DatasetModel.created_by,
                    user_id_column=DatasetModel.created_by_user_id,
                    user_id=user_id,
                )
            )
        )
        analysis_claim_ids = (
            select(ClaimAnalysisModel.claim_id)
            .join(AnalysisModel, AnalysisModel.analysis_id == ClaimAnalysisModel.analysis_id)
            .where(
                self._attribution_predicate(
                    created_by_column=AnalysisModel.executed_by,
                    user_id_column=AnalysisModel.executed_by_user_id,
                    user_id=user_id,
                )
            )
        )
        stmt = select(ClaimModel).where(
            or_(
                self._attribution_predicate(
                    created_by_column=ClaimModel.created_by,
                    user_id_column=ClaimModel.created_by_user_id,
                    user_id=user_id,
                ),
                ClaimModel.claim_id.in_(dataset_claim_ids),
                ClaimModel.claim_id.in_(analysis_claim_ids),
            )
        )
        if project_filter:
            stmt = stmt.where(ClaimModel.project_id.in_(project_filter))
        return stmt.order_by(ClaimModel.created_at, ClaimModel.claim_id)

    def _attributed_visualization_statement(
        self,
        *,
        user_id: UUID,
        project_filter: list[str],
    ):
        stmt = (
            select(VisualizationModel)
            .join(AnalysisModel, AnalysisModel.analysis_id == VisualizationModel.analysis_id)
            .where(
                self._attribution_predicate(
                    created_by_column=VisualizationModel.created_by,
                    user_id_column=VisualizationModel.created_by_user_id,
                    user_id=user_id,
                )
            )
        )
        if project_filter:
            stmt = stmt.where(AnalysisModel.project_id.in_(project_filter))
        return stmt

    def _claim_edges_for_user_export(
        self,
        claim_ids: set[UUID],
        *,
        user_id: UUID,
        project_filter: list[str],
    ) -> list[ClaimEdge]:
        # Include a person's own links even when both claims belong to others.
        stmt = select(ClaimEdgeModel).where(
            or_(
                self._attribution_predicate(
                    created_by_column=ClaimEdgeModel.created_by,
                    user_id_column=ClaimEdgeModel.created_by_user_id,
                    user_id=user_id,
                ),
                ClaimEdgeModel.claim_id.in_([str(claim_id) for claim_id in claim_ids]),
                ClaimEdgeModel.target_claim_id.in_([str(claim_id) for claim_id in claim_ids]),
            )
        )
        if project_filter:
            stmt = stmt.join(
                ClaimModel,
                ClaimModel.claim_id == ClaimEdgeModel.claim_id,
            ).where(ClaimModel.project_id.in_(project_filter))
        stmt = stmt.order_by(ClaimEdgeModel.created_at, ClaimEdgeModel.edge_id)
        return [claim_edge_from_model(row) for row in self._session.scalars(stmt)]

    @staticmethod
    def _attribution_predicate(
        *,
        created_by_column,
        user_id_column,
        user_id: UUID,
    ):
        user_id_text = str(user_id)
        return or_(
            user_id_column == user_id_text,
            user_id_column.is_(None) & (created_by_column == user_id_text),
        )

    def query_questions(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        question_ids: set[UUID] | None = None,
        status: str | None = None,
        question_type: str | None = None,
        search: str | None = None,
        created_by: str | None = None,
        client_capture_id: str | None = None,
        parent_question_id: UUID | None = None,
        ancestor_question_id: UUID | None = None,
        superseded_by_question_ids: set[UUID] | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
        updated_first: bool = False,
    ) -> tuple[list[Question], int]:
        return self.questions.query(
            project_id=project_id,
            project_ids=project_ids,
            question_ids=question_ids,
            status=status,
            question_type=question_type,
            search=search,
            created_by=created_by,
            client_capture_id=client_capture_id,
            parent_question_id=parent_question_id,
            ancestor_question_id=ancestor_question_id,
            superseded_by_question_ids=superseded_by_question_ids,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
            updated_first=updated_first,
        )

    def query_question_refactors(
        self,
        *,
        question_id: UUID,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[QuestionRefactor], int]:
        return self.question_refactors.query(
            question_id=question_id,
            limit=limit,
            offset=offset,
        )

    def query_experiments(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        primary_question_id: UUID | None = None,
        status: str | None = None,
        search: str | None = None,
        session_id: UUID | None = None,
        dataset_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Experiment], int]:
        return self.experiments.query(
            project_id=project_id,
            project_ids=project_ids,
            primary_question_id=primary_question_id,
            status=status,
            search=search,
            session_id=session_id,
            dataset_id=dataset_id,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def experiment_has_session(
        self,
        *,
        experiment_id: UUID,
        session_id: UUID,
    ) -> bool:
        return self.experiments.has_session(experiment_id, session_id)

    def add_experiment_session(
        self,
        *,
        experiment_id: UUID,
        session_id: UUID,
        created_by: str | None,
        created_by_user_id: UUID | None,
        created_at: datetime,
    ) -> bool:
        return self.experiments.add_session(
            experiment_id=experiment_id,
            session_id=session_id,
            created_by=created_by,
            created_by_user_id=created_by_user_id,
            created_at=created_at,
        )

    def remove_experiment_session(
        self,
        *,
        experiment_id: UUID,
        session_id: UUID,
    ) -> bool:
        return self.experiments.remove_session(experiment_id, session_id)

    def query_experiment_sessions(
        self,
        *,
        experiment_id: UUID,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[Session], int]:
        return self.experiments.query_sessions(
            experiment_id=experiment_id,
            limit=limit,
            offset=offset,
        )

    def experiment_has_dataset(
        self,
        *,
        experiment_id: UUID,
        dataset_id: UUID,
    ) -> bool:
        return self.experiments.has_dataset(experiment_id, dataset_id)

    def add_experiment_dataset(
        self,
        *,
        experiment_id: UUID,
        dataset_id: UUID,
        created_by: str | None,
        created_by_user_id: UUID | None,
        created_at: datetime,
    ) -> bool:
        return self.experiments.add_dataset(
            experiment_id=experiment_id,
            dataset_id=dataset_id,
            created_by=created_by,
            created_by_user_id=created_by_user_id,
            created_at=created_at,
        )

    def remove_experiment_dataset(
        self,
        *,
        experiment_id: UUID,
        dataset_id: UUID,
    ) -> bool:
        return self.experiments.remove_dataset(experiment_id, dataset_id)

    def query_experiment_datasets(
        self,
        *,
        experiment_id: UUID,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[Dataset], int]:
        return self.experiments.query_datasets(
            experiment_id=experiment_id,
            limit=limit,
            offset=offset,
        )

    def query_datasets(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Dataset], int]:
        return self.datasets.query(
            project_id=project_id,
            project_ids=project_ids,
            status=status,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_notes(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        note_ids: set[UUID] | None = None,
        status: str | None = None,
        search: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        client_capture_id: str | None = None,
        capture_bundle_id: str | None = None,
        capture_source: str | None = None,
        evidence_content_hash: str | None = None,
        target_entity_type: str | None = None,
        target_entity_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Note], int]:
        return self.notes.query(
            project_id=project_id,
            project_ids=project_ids,
            note_ids=note_ids,
            status=status,
            search=search,
            created_by=created_by,
            since=since,
            until=until,
            client_capture_id=client_capture_id,
            capture_bundle_id=capture_bundle_id,
            capture_source=capture_source,
            evidence_content_hash=evidence_content_hash,
            target_entity_type=target_entity_type,
            target_entity_id=target_entity_id,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def project_ids_with_search_matches(
        self,
        *,
        search: str,
        project_ids: set[UUID] | None = None,
        limit: int | None = None,
    ) -> set[UUID]:
        self._session.flush()
        if project_ids is not None and not project_ids:
            return set()
        pattern = substring_pattern(search)
        if pattern is None:
            return set()

        project_values = uuid_values(project_ids) if project_ids is not None else None
        question_stmt = select(QuestionModel.project_id).where(
            or_(
                QuestionModel.text.ilike(pattern, escape="\\"),
                QuestionModel.hypothesis.ilike(pattern, escape="\\"),
            )
        )
        note_stmt = select(NoteModel.project_id).where(
            or_(
                NoteModel.raw_content.ilike(pattern, escape="\\"),
                NoteModel.transcribed_text.ilike(pattern, escape="\\"),
            )
        )
        if project_values is not None:
            question_stmt = question_stmt.where(QuestionModel.project_id.in_(project_values))
            note_stmt = note_stmt.where(NoteModel.project_id.in_(project_values))

        matching_projects = question_stmt.union(note_stmt).subquery()
        stmt = select(matching_projects.c.project_id).order_by(matching_projects.c.project_id)
        rows = self._session.scalars(apply_pagination(stmt, limit=limit, offset=0))
        return {ensure_uuid(project_id) for project_id in rows}

    def search_graph_nodes(
        self,
        *,
        project_id: UUID,
        query: str,
        entity_types: Sequence[str],
        limit: int,
    ) -> list[GraphSearchHit]:
        # Function-local import: graph_query imports this package (via
        # sqlalchemy_repository_parts.common), so a module-level import would
        # form a cycle whenever graph_query is imported first.
        from lab_tracker.graph_query import GraphQueryService

        project = self.projects.get(project_id)
        if project is None:
            raise NotFoundError("Project does not exist.")
        return GraphQueryService(self._session).search(
            project,
            query=query,
            entity_types=entity_types,
            statuses=None,
            limit=limit,
            offset=0,
        ).items

    def query_sessions(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        session_type: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Session], int]:
        return self.sessions.query(
            project_id=project_id,
            project_ids=project_ids,
            status=status,
            session_type=session_type,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_acquisition_outputs(
        self,
        *,
        session_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[AcquisitionOutput], int]:
        return self.acquisition_outputs.query(
            session_id=session_id,
            limit=limit,
            offset=offset,
        )

    def query_dataset_files(
        self,
        *,
        dataset_id: UUID,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[DatasetFile], int]:
        return self.datasets.query_files(dataset_id=dataset_id, limit=limit, offset=offset)

    def query_analyses(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        dataset_id: UUID | None = None,
        question_id: UUID | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Analysis], int]:
        return self.analyses.query(
            project_id=project_id,
            project_ids=project_ids,
            dataset_id=dataset_id,
            question_id=question_id,
            status=status,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_claims(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        dataset_id: UUID | None = None,
        analysis_id: UUID | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Claim], int]:
        return self.claims.query(
            project_id=project_id,
            project_ids=project_ids,
            status=status,
            dataset_id=dataset_id,
            analysis_id=analysis_id,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_claim_edges(
        self,
        *,
        project_id: UUID | None = None,
        claim_id: UUID | None = None,
        target_claim_id: UUID | None = None,
        relation: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[ClaimEdge], int]:
        return self.claim_edges.query(
            project_id=project_id,
            claim_id=claim_id,
            target_claim_id=target_claim_id,
            relation=relation,
            limit=limit,
            offset=offset,
        )

    def query_exploration_nodes(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        node_type: str | None = None,
        status: str | None = None,
        target_entity_type: str | None = None,
        target_entity_id: UUID | None = None,
        created_by: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[ExplorationNode], int]:
        return self.exploration_nodes.query(
            project_id=project_id,
            project_ids=project_ids,
            node_type=node_type,
            status=status,
            target_entity_type=target_entity_type,
            target_entity_id=target_entity_id,
            created_by=created_by,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def project_coverage_summary(self, project_id: UUID) -> ProjectCoverageSummary:
        return project_coverage_summary(self._session, project_id)

    def query_provenance_links(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[ProvenanceLink], int]:
        return self.provenance_links.query(
            project_id=project_id,
            project_ids=project_ids,
            status=status,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_entity_versions(
        self,
        *,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        change_set_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[EntityVersion], int]:
        return self.entity_versions.query(
            entity_type=entity_type,
            entity_id=entity_id,
            change_set_id=change_set_id,
            limit=limit,
            offset=offset,
        )

    def query_goals(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        accessible_project_ids: set[UUID] | None = None,
        goal_type: str | None = None,
        status: str | None = None,
        target_entity_type: str | None = None,
        target_entity_id: UUID | None = None,
        target_entity_keys: set[tuple[str, UUID]] | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Goal], int]:
        return self.goals.query(
            project_id=project_id,
            project_ids=project_ids,
            accessible_project_ids=accessible_project_ids,
            goal_type=goal_type,
            status=status,
            target_entity_type=target_entity_type,
            target_entity_id=target_entity_id,
            target_entity_keys=target_entity_keys,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_goal_links(
        self,
        *,
        goal_id: UUID | None = None,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        link_status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[GoalLink], int]:
        return self.goals.query_links(
            goal_id=goal_id,
            entity_type=entity_type,
            entity_id=entity_id,
            link_status=link_status,
            limit=limit,
            offset=offset,
        )

    def query_visualizations(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        analysis_id: UUID | None = None,
        claim_id: UUID | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Visualization], int]:
        return self.visualizations.query(
            project_id=project_id,
            project_ids=project_ids,
            analysis_id=analysis_id,
            claim_id=claim_id,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )

    def query_graph_change_sets(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        source_note_id: UUID | None = None,
        draft_mode: str | None = None,
        purpose: str | None = None,
        batch_key: str | None = None,
        statuses: set[str] | None = None,
        assigned_to_user_id: UUID | None = None,
        unassigned_only: bool = False,
        limit: int | None = None,
        offset: int = 0,
        include_operations: bool = True,
    ) -> tuple[list[GraphChangeSet], int]:
        return self.graph_change_sets.query(
            project_id=project_id,
            project_ids=project_ids,
            status=status,
            source_note_id=source_note_id,
            draft_mode=draft_mode,
            purpose=purpose,
            batch_key=batch_key,
            statuses=statuses,
            assigned_to_user_id=assigned_to_user_id,
            unassigned_only=unassigned_only,
            limit=limit,
            offset=offset,
            include_operations=include_operations,
        )

    def query_draft_quality_rows(
        self,
        *,
        project_id: UUID,
        since: datetime | None,
    ) -> list[DraftQualityRow]:
        return self.graph_change_sets.draft_quality_rows(project_id=project_id, since=since)

    def claim_graph_change_set_for_commit(
        self,
        change_set_id: UUID,
    ) -> GraphChangeSet | None:
        return self.graph_change_sets.claim_for_commit(change_set_id)

    def get_graph_draft_batch_settings_by_project(
        self,
        project_id: UUID,
        *,
        user_id: UUID | None = None,
    ) -> GraphDraftBatchSettings | None:
        return self.graph_draft_batch_settings.get_by_project(
            project_id,
            user_id=user_id,
        )

    def list_graph_draft_batch_settings_for_project(
        self,
        project_id: UUID,
    ) -> list[GraphDraftBatchSettings]:
        return self.graph_draft_batch_settings.list_for_project(project_id)

    def list_due_graph_draft_batch_settings(
        self,
        now: datetime,
    ) -> list[GraphDraftBatchSettings]:
        return self.graph_draft_batch_settings.list_due(now)

    def claim_due_graph_draft_batch_settings(
        self,
        settings_id: UUID,
        *,
        observed_next_run_at: datetime,
        next_run_at: datetime,
        updated_at: datetime,
        updated_by: str | None,
    ) -> GraphDraftBatchSettings | None:
        return self.graph_draft_batch_settings.claim_due(
            settings_id,
            observed_next_run_at=observed_next_run_at,
            next_run_at=next_run_at,
            updated_at=updated_at,
            updated_by=updated_by,
        )

    def get_graph_draft_batch_run_by_key(self, batch_key: str) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.get_by_batch_key(batch_key)

    def latest_graph_draft_batch_run(
        self,
        project_id: UUID,
        *,
        review_assignee_user_id: UUID | None = None,
        review_assignee: str | None = None,
    ) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.latest_for_project(
            project_id,
            review_assignee_user_id=review_assignee_user_id,
            review_assignee=review_assignee,
        )

    def active_graph_draft_batch_runs(
        self,
        project_id: UUID,
        *,
        review_assignee_user_id: UUID | None = None,
        review_assignee: str | None = None,
    ) -> list[GraphDraftBatchRun]:
        return self.graph_draft_batch_runs.active_for_project(
            project_id,
            review_assignee_user_id=review_assignee_user_id,
            review_assignee=review_assignee,
        )

    def latest_successful_graph_draft_batch_run(
        self,
        project_id: UUID,
        *,
        review_assignee_user_id: UUID | None = None,
        review_assignee: str | None = None,
    ) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.latest_successful_for_project(
            project_id,
            review_assignee_user_id=review_assignee_user_id,
            review_assignee=review_assignee,
        )

    def successful_graph_draft_batch_source_note_ids_at_window_end(
        self,
        project_id: UUID,
        window_end: datetime,
        *,
        review_assignee_user_id: UUID | None = None,
        review_assignee: str | None = None,
    ) -> set[UUID]:
        return self.graph_draft_batch_runs.successful_source_note_ids_at_window_end(
            project_id,
            window_end,
            review_assignee_user_id=review_assignee_user_id,
            review_assignee=review_assignee,
        )

    def query_graph_draft_batch_runs(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        assigned_to_user_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[GraphDraftBatchRun], int]:
        return self.graph_draft_batch_runs.query(
            project_id=project_id,
            project_ids=project_ids,
            status=status,
            assigned_to_user_id=assigned_to_user_id,
            limit=limit,
            offset=offset,
        )

    def claim_next_pending_graph_draft_batch_run(
        self,
        *,
        claimed_at: datetime,
        lease_until: datetime,
        claim_token: UUID,
    ) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.claim_next_pending(
            claimed_at=claimed_at,
            lease_until=lease_until,
            claim_token=claim_token,
        )

    def claim_graph_draft_batch_run(
        self,
        run_id: UUID,
        *,
        claimed_at: datetime,
        lease_until: datetime,
        claim_token: UUID,
    ) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.claim(
            run_id,
            claimed_at=claimed_at,
            lease_until=lease_until,
            claim_token=claim_token,
        )

    def renew_graph_draft_batch_run_claim(
        self,
        run_id: UUID,
        claim_token: UUID,
        *,
        renewed_at: datetime,
        lease_until: datetime,
    ) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.renew_claim(
            run_id,
            claim_token,
            renewed_at=renewed_at,
            lease_until=lease_until,
        )

    def finish_graph_draft_batch_run_claim(
        self,
        run: GraphDraftBatchRun,
        claim_token: UUID,
        *,
        finished_at: datetime,
    ) -> GraphDraftBatchRun | None:
        return self.graph_draft_batch_runs.finish_claim(
            run,
            claim_token,
            finished_at=finished_at,
        )
