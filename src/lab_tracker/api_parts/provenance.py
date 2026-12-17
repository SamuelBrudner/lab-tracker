"""Provenance on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import (
    EntityVersionService,
    OwnershipReassignmentService,
    ProvenanceLinkService,
    PublicationReadinessService,
    RecordExportService,
    SupervisionService,
)


class ProvenanceApiMixin:
    create_supervision_edge = tracked(
        lambda api: api.supervision,
        SupervisionService.create_supervision_edge,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.SUPERVISION_EDGE,
        resource_id_attr="edge_id",
        project_id_attr=None,
    )

    get_supervision_edge = expose(
        lambda api: api.supervision, SupervisionService.get_supervision_edge
    )

    list_supervision_edges = expose(
        lambda api: api.supervision, SupervisionService.list_supervision_edges
    )

    update_supervision_edge = tracked(
        lambda api: api.supervision,
        SupervisionService.update_supervision_edge,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.SUPERVISION_EDGE,
        resource_id_arg="edge_id",
        project_id_attr=None,
    )

    delete_supervision_edge = tracked(
        lambda api: api.supervision,
        SupervisionService.delete_supervision_edge,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.SUPERVISION_EDGE,
        resource_id_arg="edge_id",
        project_id_attr=None,
    )

    reassign_ownership = expose(
        lambda api: api.ownership_reassignments, OwnershipReassignmentService.reassign_ownership
    )

    get_ownership_reassignment = expose(
        lambda api: api.ownership_reassignments,
        OwnershipReassignmentService.get_ownership_reassignment,
    )

    list_ownership_reassignments = expose(
        lambda api: api.ownership_reassignments,
        OwnershipReassignmentService.list_ownership_reassignments,
    )

    export_user_records = tracked(
        lambda api: api.record_exports,
        RecordExportService.export_user_records,
        verb=UsageEventVerb.EXPORT,
        resource_type=UsageEventResourceType.RECORD_EXPORT,
        project_id_attr=None,
    )

    export_goal_artifact = tracked(
        lambda api: api.record_exports,
        RecordExportService.export_goal_artifact,
        verb=UsageEventVerb.EXPORT,
        resource_type=UsageEventResourceType.GOAL,
        resource_id_arg="goal_id",
        suppress_opaque_target_not_found=True,
    )

    export_question_subtree = tracked(
        lambda api: api.record_exports,
        RecordExportService.export_question_subtree,
        verb=UsageEventVerb.EXPORT,
        resource_type=UsageEventResourceType.QUESTION,
        resource_id_arg="root_id",
        suppress_opaque_target_not_found=True,
    )

    check_publication_readiness = expose(
        lambda api: api.publication_readiness, PublicationReadinessService.check
    )

    list_entity_versions = expose(
        lambda api: api.entity_versions, EntityVersionService.list_entity_versions
    )

    query_entity_versions = expose(
        lambda api: api.entity_versions, EntityVersionService.query_entity_versions
    )

    diff_entity_versions = expose(
        lambda api: api.entity_versions, EntityVersionService.diff_entity_versions
    )

    get_provenance_link = expose(
        lambda api: api.provenance_links, ProvenanceLinkService.get_provenance_link
    )

    get_provenance_link_for_read = expose(
        lambda api: api.provenance_links, ProvenanceLinkService.get_provenance_link_for_read
    )

    list_provenance_links = expose(
        lambda api: api.provenance_links, ProvenanceLinkService.list_provenance_links
    )

    update_provenance_link_status = tracked(
        lambda api: api.provenance_links,
        ProvenanceLinkService.update_status,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.PROVENANCE_LINK,
        resource_id_arg="link_id",
    )
