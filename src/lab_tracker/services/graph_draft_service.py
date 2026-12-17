"""Compatibility façade over focused graph-draft lifecycle coordinators."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from lab_tracker.auth import AuthContext
from lab_tracker.delegation import Delegate
from lab_tracker.graph_drafting import GraphDraftClient
from lab_tracker.models import (
    ExternalContextPolicy,
    GraphChangeSet,
    GraphDraftBatchRun,
    GraphDraftMode,
    Note,
)
from lab_tracker.services.graph_draft_batch_policy import (
    BatchReviewer,
    BatchRunQuery,
)
from lab_tracker.services.graph_draft_commit import TransactionalDraftCommitCoordinator
from lab_tracker.services.graph_draft_delegation import DelegatedCurationCoordinator
from lab_tracker.services.graph_draft_generation import (
    DEFAULT_BATCH_RETRY_ATTEMPTS,
    GraphDraftGenerationCoordinator,
)
from lab_tracker.services.graph_draft_records import GraphDraftRecords
from lab_tracker.services.graph_draft_review import GraphDraftReviewCoordinator
from lab_tracker.services.graph_draft_revision_inputs import RevisionInputs, RevisionUpload
from lab_tracker.services.graph_draft_scheduling import BatchSchedulingCoordinator

__all__ = ["GraphDraftService", "RevisionInputs", "RevisionUpload"]


_forward = Delegate["GraphDraftService"]()


@dataclass(kw_only=True, eq=False, repr=False)
class GraphDraftService:
    """Expose the public draft operations and keep worker-only arguments private."""

    records: GraphDraftRecords
    generation: GraphDraftGenerationCoordinator
    review: GraphDraftReviewCoordinator
    commit: TransactionalDraftCommitCoordinator
    scheduling: BatchSchedulingCoordinator
    delegation: DelegatedCurationCoordinator

    def create_graph_draft_from_note(
        self,
        note_id: UUID,
        *,
        draft_client: GraphDraftClient,
        mode: GraphDraftMode = GraphDraftMode.GRAPH_CONTEXT,
        user_hint: str | None = None,
        actor: AuthContext | None = None,
        external_provider_acknowledged: bool = False,
    ) -> GraphChangeSet:
        return self.generation.create_graph_draft_from_note(
            note_id,
            draft_client=draft_client,
            mode=mode,
            user_hint=user_hint,
            actor=actor,
            external_provider_acknowledged=external_provider_acknowledged,
        )

    def create_analysis_graph_draft_from_note(
        self,
        note_id: UUID,
        *,
        draft_client: GraphDraftClient,
        actor: AuthContext | None = None,
        external_provider_acknowledged: bool = False,
    ) -> GraphChangeSet:
        return self.generation.create_analysis_graph_draft_from_note(
            note_id,
            draft_client=draft_client,
            actor=actor,
            external_provider_acknowledged=external_provider_acknowledged,
        )

    apply_delegated_curation = _forward(
        lambda draft: draft.delegation, DelegatedCurationCoordinator.apply_delegated_curation
    )

    def create_batch_graph_draft(
        self,
        notes: list[Note],
        *,
        draft_client: GraphDraftClient,
        user_hint: str | None = None,
        actor: AuthContext | None = None,
        window: tuple[datetime, datetime] | None = None,
        batch_key: str | None = None,
        review_assignee: str | None = None,
        review_assignee_user_id: UUID | None = None,
        max_attempts: int = DEFAULT_BATCH_RETRY_ATTEMPTS,
        retry_backoff_seconds: float = 0.0,
    ) -> GraphChangeSet:
        return self.generation.create_batch_graph_draft(
            notes,
            draft_client=draft_client,
            user_hint=user_hint,
            actor=actor,
            window=window,
            batch_key=batch_key,
            review_assignee=review_assignee,
            review_assignee_user_id=review_assignee_user_id,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )

    get_graph_change_set = _forward(
        lambda draft: draft.records, GraphDraftRecords.get_graph_change_set
    )

    get_graph_change_set_for_read = _forward(
        lambda draft: draft.records, GraphDraftRecords.get_graph_change_set_for_read
    )

    list_graph_change_sets = _forward(
        lambda draft: draft.records, GraphDraftRecords.list_graph_change_sets
    )

    query_graph_change_sets = _forward(
        lambda draft: draft.records, GraphDraftRecords.query_graph_change_sets
    )

    query_batch_graph_drafts = _forward(
        lambda draft: draft.records, GraphDraftRecords.query_batch_graph_drafts
    )

    update_graph_change_operation = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.update_graph_change_operation
    )

    bulk_accept_graph_change_operations = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.bulk_accept_graph_change_operations
    )

    decide_graph_draft_group = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.decide_graph_draft_group
    )

    decide_graph_draft_clarification = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.decide_graph_draft_clarification
    )

    submit_graph_change_set = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.submit_graph_change_set
    )

    review_graph_change_set = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.review_graph_change_set
    )

    revise_graph_change_set = _forward(
        lambda draft: draft.review, GraphDraftReviewCoordinator.revise_graph_change_set
    )

    commit_graph_change_set = _forward(
        lambda draft: draft.commit, TransactionalDraftCommitCoordinator.commit_graph_change_set
    )

    build_graph_context_for_note = _forward(
        lambda draft: draft.generation, GraphDraftGenerationCoordinator.build_graph_context_for_note
    )

    def build_batch_graph_context(
        self,
        notes: list[Note],
        *,
        window: tuple[datetime, datetime] | None = None,
        actor: AuthContext | None = None,
        context_owner: BatchReviewer | None = None,
        external_context_policy: ExternalContextPolicy | None = None,
    ) -> dict[str, Any]:
        return self.generation.build_batch_graph_context(
            notes,
            window=window,
            actor=actor,
            context_owner=context_owner,
            external_context_policy=external_context_policy,
        )

    get_graph_draft_batch_settings = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.get_graph_draft_batch_settings
    )

    update_graph_draft_batch_settings = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.update_graph_draft_batch_settings
    )

    run_graph_draft_batch_for_project = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.run_graph_draft_batch_for_project
    )

    enqueue_graph_draft_batch_for_project = _forward(
        lambda draft: draft.scheduling,
        BatchSchedulingCoordinator.enqueue_graph_draft_batch_for_project,
    )

    process_next_graph_draft_batch_run = _forward(
        lambda draft: draft.scheduling,
        BatchSchedulingCoordinator.process_next_graph_draft_batch_run,
    )

    claim_next_graph_draft_batch_run = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.claim_next_graph_draft_batch_run
    )

    def execute_graph_draft_batch_run(
        self,
        run_id: UUID,
        *,
        draft_client: GraphDraftClient,
        actor: AuthContext | None = None,
    ) -> GraphDraftBatchRun:
        return self.scheduling.execute_graph_draft_batch_run(
            run_id,
            draft_client=draft_client,
            actor=actor,
        )

    get_graph_draft_batch_run = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.get_graph_draft_batch_run
    )

    run_due_graph_draft_batches = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.run_due_graph_draft_batches
    )

    enqueue_due_graph_draft_batches = _forward(
        lambda draft: draft.scheduling, BatchSchedulingCoordinator.enqueue_due_graph_draft_batches
    )

    def query_graph_draft_batch_runs(
        self,
        query: BatchRunQuery,
    ) -> tuple[list[GraphDraftBatchRun], int]:
        return self.scheduling.query_graph_draft_batch_runs(query)
