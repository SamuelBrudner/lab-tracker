"""Graph drafts on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import GraphDraftService


class GraphDraftsApiMixin:
    create_graph_draft_from_note = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.create_graph_draft_from_note,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_attr="change_set_id",
    )

    apply_delegated_curation = expose(
        lambda api: api.graph_drafts, GraphDraftService.apply_delegated_curation
    )

    create_analysis_graph_draft_from_note = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.create_analysis_graph_draft_from_note,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_attr="change_set_id",
    )

    create_batch_graph_draft = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.create_batch_graph_draft,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_attr="change_set_id",
    )

    get_graph_change_set = expose(
        lambda api: api.graph_drafts, GraphDraftService.get_graph_change_set
    )

    get_graph_change_set_for_read = expose(
        lambda api: api.graph_drafts, GraphDraftService.get_graph_change_set_for_read
    )

    list_graph_change_sets = expose(
        lambda api: api.graph_drafts, GraphDraftService.list_graph_change_sets
    )

    query_graph_change_sets = expose(
        lambda api: api.graph_drafts, GraphDraftService.query_graph_change_sets
    )

    query_batch_graph_drafts = expose(
        lambda api: api.graph_drafts, GraphDraftService.query_batch_graph_drafts
    )

    update_graph_change_operation = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.update_graph_change_operation,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
        project_id_attr=None,
    )

    bulk_accept_graph_change_operations = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.bulk_accept_graph_change_operations,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    decide_graph_draft_group = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.decide_graph_draft_group,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    decide_graph_draft_clarification = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.decide_graph_draft_clarification,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    submit_graph_change_set = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.submit_graph_change_set,
        verb=UsageEventVerb.SUBMIT,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    review_graph_change_set = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.review_graph_change_set,
        verb=UsageEventVerb.REVIEW,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    revise_graph_change_set = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.revise_graph_change_set,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    commit_graph_change_set = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.commit_graph_change_set,
        verb=UsageEventVerb.COMMIT,
        resource_type=UsageEventResourceType.GRAPH_CHANGE_SET,
        resource_id_arg="change_set_id",
    )

    build_graph_context_for_note = expose(
        lambda api: api.graph_drafts, GraphDraftService.build_graph_context_for_note
    )

    build_batch_graph_context = expose(
        lambda api: api.graph_drafts, GraphDraftService.build_batch_graph_context
    )

    get_graph_draft_batch_settings = expose(
        lambda api: api.graph_drafts, GraphDraftService.get_graph_draft_batch_settings
    )

    update_graph_draft_batch_settings = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.update_graph_draft_batch_settings,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GRAPH_DRAFT_BATCH_SETTINGS,
        resource_id_attr="settings_id",
    )

    run_graph_draft_batch_for_project = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.run_graph_draft_batch_for_project,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GRAPH_DRAFT_BATCH_RUN,
        resource_id_attr="run_id",
    )

    enqueue_graph_draft_batch_for_project = tracked(
        lambda api: api.graph_drafts,
        GraphDraftService.enqueue_graph_draft_batch_for_project,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GRAPH_DRAFT_BATCH_RUN,
        resource_id_attr="run_id",
    )

    process_next_graph_draft_batch_run = expose(
        lambda api: api.graph_drafts, GraphDraftService.process_next_graph_draft_batch_run
    )

    execute_graph_draft_batch_run = expose(
        lambda api: api.graph_drafts, GraphDraftService.execute_graph_draft_batch_run
    )

    get_graph_draft_batch_run = expose(
        lambda api: api.graph_drafts, GraphDraftService.get_graph_draft_batch_run
    )

    run_due_graph_draft_batches = expose(
        lambda api: api.graph_drafts, GraphDraftService.run_due_graph_draft_batches
    )

    enqueue_due_graph_draft_batches = expose(
        lambda api: api.graph_drafts, GraphDraftService.enqueue_due_graph_draft_batches
    )

    query_graph_draft_batch_runs = expose(
        lambda api: api.graph_drafts, GraphDraftService.query_graph_draft_batch_runs
    )
