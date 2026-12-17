"""Goals on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import GoalService


class GoalsApiMixin:
    create_goal = tracked(
        lambda api: api.goals,
        GoalService.create_goal,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GOAL,
        resource_id_attr="goal_id",
    )

    get_goal = expose(lambda api: api.goals, GoalService.get_goal)

    require_goal_read = expose(lambda api: api.goals, GoalService.require_goal_read)

    list_goals = expose(lambda api: api.goals, GoalService.list_goals)

    update_goal = tracked(
        lambda api: api.goals,
        GoalService.update_goal,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GOAL,
        resource_id_arg="goal_id",
    )

    delete_goal = tracked(
        lambda api: api.goals,
        GoalService.delete_goal,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.GOAL,
        resource_id_arg="goal_id",
    )

    link_node_to_goal = tracked(
        lambda api: api.goals,
        GoalService.link_node_to_goal,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.GOAL_LINK,
        resource_id_attr="link_id",
        project_id_attr=None,
    )

    update_goal_link = tracked(
        lambda api: api.goals,
        GoalService.update_goal_link,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GOAL_LINK,
        resource_id_arg="link_id",
        project_id_attr=None,
    )

    delete_goal_link = tracked(
        lambda api: api.goals,
        GoalService.delete_goal_link,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.GOAL_LINK,
        resource_id_arg="link_id",
        project_id_attr=None,
    )

    list_node_goals = expose(lambda api: api.goals, GoalService.list_node_goals)
