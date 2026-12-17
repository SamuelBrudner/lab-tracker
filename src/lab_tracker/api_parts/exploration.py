"""Exploration on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import ExplorationService


class ExplorationApiMixin:
    create_exploration_node = tracked(
        lambda api: api.exploration,
        ExplorationService.create_exploration_node,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.EXPLORATION_NODE,
        resource_id_attr="node_id",
    )

    get_exploration_node = expose(
        lambda api: api.exploration, ExplorationService.get_exploration_node
    )

    get_exploration_node_for_read = expose(
        lambda api: api.exploration, ExplorationService.get_exploration_node_for_read
    )

    list_exploration_nodes = expose(
        lambda api: api.exploration, ExplorationService.list_exploration_nodes
    )

    update_exploration_node = tracked(
        lambda api: api.exploration,
        ExplorationService.update_exploration_node,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.EXPLORATION_NODE,
        resource_id_arg="node_id",
    )

    delete_exploration_node = tracked(
        lambda api: api.exploration,
        ExplorationService.delete_exploration_node,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.EXPLORATION_NODE,
        resource_id_arg="node_id",
    )
