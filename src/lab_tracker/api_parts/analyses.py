"""Analyses on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import AnalysisService, ClaimService, VisualizationService


class AnalysesApiMixin:
    create_analysis = tracked(
        lambda api: api.analyses,
        AnalysisService.create_analysis,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.ANALYSIS,
        resource_id_attr="analysis_id",
    )

    get_analysis = expose(lambda api: api.analyses, AnalysisService.get_analysis)

    get_analysis_for_read = expose(lambda api: api.analyses, AnalysisService.get_analysis_for_read)

    list_analyses = expose(lambda api: api.analyses, AnalysisService.list_analyses)

    update_analysis = tracked(
        lambda api: api.analyses,
        AnalysisService.update_analysis,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.ANALYSIS,
        resource_id_arg="analysis_id",
    )

    delete_analysis = tracked(
        lambda api: api.analyses,
        AnalysisService.delete_analysis,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.ANALYSIS,
        resource_id_arg="analysis_id",
    )

    commit_analysis = tracked(
        lambda api: api.analyses,
        AnalysisService.commit_analysis,
        verb=UsageEventVerb.COMMIT,
        resource_type=UsageEventResourceType.ANALYSIS,
        resource_id_arg="analysis_id",
    )

    create_claim = tracked(
        lambda api: api.claims,
        ClaimService.create_claim,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.CLAIM,
        resource_id_attr="claim_id",
    )

    get_claim = expose(lambda api: api.claims, ClaimService.get_claim)

    get_claim_for_read = expose(lambda api: api.claims, ClaimService.get_claim_for_read)

    list_claims = expose(lambda api: api.claims, ClaimService.list_claims)

    interpret_claims = expose(lambda api: api.claims, ClaimService.interpret_claims)

    update_claim = tracked(
        lambda api: api.claims,
        ClaimService.update_claim,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.CLAIM,
        resource_id_arg="claim_id",
    )

    delete_claim = tracked(
        lambda api: api.claims,
        ClaimService.delete_claim,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.CLAIM,
        resource_id_arg="claim_id",
    )

    create_claim_edge = tracked(
        lambda api: api.claims,
        ClaimService.create_claim_edge,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.CLAIM_EDGE,
        resource_id_attr="edge_id",
        project_id_attr=None,
    )

    delete_claim_edge = tracked(
        lambda api: api.claims,
        ClaimService.delete_claim_edge,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.CLAIM_EDGE,
        resource_id_arg="edge_id",
        project_id_attr=None,
    )

    list_claim_edges = expose(lambda api: api.claims, ClaimService.list_claim_edges)

    create_visualization = tracked(
        lambda api: api.visualizations,
        VisualizationService.create_visualization,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.VISUALIZATION,
        resource_id_attr="viz_id",
    )

    get_visualization = expose(
        lambda api: api.visualizations, VisualizationService.get_visualization
    )

    get_visualization_for_read = expose(
        lambda api: api.visualizations, VisualizationService.get_visualization_for_read
    )

    list_visualizations = expose(
        lambda api: api.visualizations, VisualizationService.list_visualizations
    )

    update_visualization = tracked(
        lambda api: api.visualizations,
        VisualizationService.update_visualization,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.VISUALIZATION,
        resource_id_arg="viz_id",
    )

    delete_visualization = tracked(
        lambda api: api.visualizations,
        VisualizationService.delete_visualization,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.VISUALIZATION,
        resource_id_arg="viz_id",
    )
