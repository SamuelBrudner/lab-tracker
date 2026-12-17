"""Projects on the public LabTrackerAPI."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.auth import AuthContext
from lab_tracker.models import (
    DraftQualityLedger,
    UsageEventResourceType,
    UsageEventVerb,
)
from lab_tracker.services import (
    DraftQualityService,
    ProjectAuthorizationPolicy,
    ProjectService,
)


class ProjectsApiMixin:
    if TYPE_CHECKING:
        draft_quality: DraftQualityService

    create_project = tracked(
        lambda api: api.projects,
        ProjectService.create_project,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.PROJECT,
        resource_id_attr="project_id",
    )

    create_project_result = tracked(
        lambda api: api.projects,
        ProjectService.create_project_result,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.PROJECT,
        resource_id_attr="project_id",
    )

    get_project = expose(lambda api: api.projects, ProjectService.get_project)

    get_project_for_read = expose(lambda api: api.projects, ProjectService.get_project_for_read)

    list_projects = expose(lambda api: api.projects, ProjectService.list_projects)

    def draft_quality_ledger(
        self,
        project_id: UUID,
        *,
        since: datetime | None = None,
        actor: AuthContext | None = None,
    ) -> DraftQualityLedger:
        """Read the draft-quality ledger; the route records the VIEW after this succeeds."""

        return self.draft_quality.ledger(project_id, since=since, actor=actor)

    update_project = tracked(
        lambda api: api.projects,
        ProjectService.update_project,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.PROJECT,
        resource_id_arg="project_id",
    )

    # A deleted project cannot be a foreign key on the usage event.
    delete_project = tracked(
        lambda api: api.projects,
        ProjectService.delete_project,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.PROJECT,
        resource_id_arg="project_id",
        project_id_attr=None,
    )

    create_project_group = tracked(
        lambda api: api.projects,
        ProjectService.create_project_group,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.PROJECT_GROUP,
        resource_id_attr="group_id",
        project_id_attr=None,
    )

    get_project_group = expose(lambda api: api.projects, ProjectService.get_project_group)

    get_project_group_for_read = expose(
        lambda api: api.projects, ProjectService.get_project_group_for_read
    )

    list_project_groups = expose(lambda api: api.projects, ProjectService.list_project_groups)

    update_project_group = tracked(
        lambda api: api.projects,
        ProjectService.update_project_group,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.PROJECT_GROUP,
        resource_id_arg="group_id",
        project_id_attr=None,
    )

    delete_project_group = tracked(
        lambda api: api.projects,
        ProjectService.delete_project_group,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.PROJECT_GROUP,
        resource_id_arg="group_id",
        project_id_attr=None,
    )

    get_project_membership = expose(lambda api: api.projects, ProjectService.get_project_membership)

    get_project_membership_for_user = expose(
        lambda api: api.projects, ProjectService.get_project_membership_for_user
    )

    list_project_memberships = expose(
        lambda api: api.projects, ProjectService.list_project_memberships
    )

    upsert_project_membership = tracked(
        lambda api: api.projects,
        ProjectService.upsert_project_membership,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.PROJECT_MEMBERSHIP,
        resource_id_attr="membership_id",
    )

    update_project_membership = tracked(
        lambda api: api.projects,
        ProjectService.update_project_membership,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.PROJECT_MEMBERSHIP,
        resource_id_attr="membership_id",
    )

    delete_project_membership = tracked(
        lambda api: api.projects,
        ProjectService.delete_project_membership,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.PROJECT_MEMBERSHIP,
        resource_id_attr="membership_id",
    )

    get_group_membership = expose(lambda api: api.projects, ProjectService.get_group_membership)

    get_group_membership_for_user = expose(
        lambda api: api.projects, ProjectService.get_group_membership_for_user
    )

    list_group_memberships = expose(lambda api: api.projects, ProjectService.list_group_memberships)

    upsert_group_membership = tracked(
        lambda api: api.projects,
        ProjectService.upsert_group_membership,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GROUP_MEMBERSHIP,
        resource_id_attr="membership_id",
        project_id_attr=None,
    )

    update_group_membership = tracked(
        lambda api: api.projects,
        ProjectService.update_group_membership,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.GROUP_MEMBERSHIP,
        resource_id_attr="membership_id",
        project_id_attr=None,
    )

    delete_group_membership = tracked(
        lambda api: api.projects,
        ProjectService.delete_group_membership,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.GROUP_MEMBERSHIP,
        resource_id_attr="membership_id",
        project_id_attr=None,
    )

    upsert_group_project_memberships = tracked(
        lambda api: api.projects,
        ProjectService.upsert_group_project_memberships,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.PROJECT_MEMBERSHIP,
        resource_id_arg="group_id",
        project_id_attr=None,
    )

    delete_group_project_memberships = tracked(
        lambda api: api.projects,
        ProjectService.delete_group_project_memberships,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.PROJECT_MEMBERSHIP,
        resource_id_arg="group_id",
        project_id_attr=None,
    )

    accessible_project_ids = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.accessible_project_ids
    )

    project_membership_role = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.membership_role
    )

    require_project_read = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.require_read
    )

    require_project_contributor = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.require_contributor
    )

    require_project_owner = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.require_owner
    )

    group_membership_role = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.group_membership_role
    )

    require_group_read = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.require_group_read
    )

    require_group_owner = expose(
        lambda api: api.project_authorization, ProjectAuthorizationPolicy.require_group_owner
    )
