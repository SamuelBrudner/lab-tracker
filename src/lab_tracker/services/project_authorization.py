"""Project-scoped authorization policy."""

from __future__ import annotations

from uuid import UUID

from lab_tracker.auth import AuthContext, Role
from lab_tracker.errors import AuthError, PermissionDeniedError
from lab_tracker.models import (
    AcceptanceMode,
    GraphChangeOperation,
    GraphChangeSet,
    Project,
    ProjectMembershipRole,
)
from lab_tracker.services.base import BaseService, ServiceContext
from lab_tracker.services.graph_draft_delegation import (
    AcceptanceStamp,
    DelegatedCurationGate,
    DelegatedCurationGrant,
)

GROUP_READ_ROLES = {
    ProjectMembershipRole.VIEWER,
    ProjectMembershipRole.CONTRIBUTOR,
    ProjectMembershipRole.OWNER,
}
GROUP_OWNER_ROLES = {ProjectMembershipRole.OWNER}
PROJECT_READ_ROLES = {
    ProjectMembershipRole.VIEWER,
    ProjectMembershipRole.CONTRIBUTOR,
    ProjectMembershipRole.OWNER,
}
PROJECT_CONTRIBUTOR_ROLES = {
    ProjectMembershipRole.CONTRIBUTOR,
    ProjectMembershipRole.OWNER,
}
PROJECT_OWNER_ROLES = {ProjectMembershipRole.OWNER}


class ProjectAuthorizationPolicy(BaseService):
    """Project-scoped access comes from membership, not the global role.

    Project and group memberships are the grants a project owner controls, so
    a viewer account that an owner makes a project contributor can write in
    that project. Only the global admin role bypasses membership; the editor
    and viewer roles gate instance-wide actions and service-token writes
    (``service_principal_can_access``) but add or remove nothing here. The
    existing membership tests pin this contract.
    """

    def __init__(self, context: ServiceContext) -> None:
        super().__init__(context)
        # The one relaxation of the human-commit gate: a project owner's
        # delegated-curation grant, decided per principal and per proposal.
        self.delegation = DelegatedCurationGate(context)

    def delegated_curation_grant(self, project_id: UUID) -> DelegatedCurationGrant:
        return self.delegation.grant_for_project(project_id)

    def admit_graph_accept(
        self,
        actor: AuthContext | None,
        *,
        change_set: GraphChangeSet,
        operation: GraphChangeOperation,
        requested: AcceptanceMode,
    ) -> AcceptanceStamp:
        """Admit one accept: a person as asked, a delegated principal under the grant."""

        return self.delegation.admit_accept(
            actor, change_set=change_set, operation=operation, requested=requested
        )

    def require_delegated_grant(
        self,
        actor: AuthContext | None,
        *,
        change_set: GraphChangeSet,
        action: str,
    ) -> DelegatedCurationGrant:
        return self.delegation.require_grant(actor, change_set=change_set, action=action)

    def admit_graph_commit(self, actor: AuthContext | None, *, change_set: GraphChangeSet) -> str:
        """Admit a commit and name its person of record (see ``require_interactive``)."""

        return self.delegation.admit_commit(actor, change_set=change_set)

    def has_global_read(self, actor: AuthContext | None) -> bool:
        return actor is not None and actor.role == Role.ADMIN

    def has_global_write(self, actor: AuthContext | None) -> bool:
        return actor is not None and actor.role == Role.ADMIN

    def has_global_admin(self, actor: AuthContext | None) -> bool:
        return actor is not None and actor.role == Role.ADMIN

    def require_interactive(self, actor: AuthContext | None, *, action: str) -> None:
        """Reject non-interactive and unauthenticated principals at accept/commit gates.

        A delegated service token or an automation principal (e.g. the
        daily-review scheduler) may DRAFT graph proposals but must never accept
        or commit them: only a person in the loop turns a proposal into a
        committed graph edge. Pairs with :attr:`AuthContext.is_interactive`, and
        is fail-closed: only an interactive human session (USER or DEVICE) is
        admitted; SERVICE and SYSTEM principals are denied, and a missing
        (None) actor is an authentication failure.
        """

        if actor is None:
            raise AuthError("Authentication required.")
        if not actor.is_interactive:
            raise PermissionDeniedError(
                f"{action} requires an interactive human session; service "
                "tokens and automation principals may draft graph proposals "
                "but not accept or commit them."
            )

    def group_membership_role(
        self,
        group_id: UUID,
        actor: AuthContext | None,
    ) -> ProjectMembershipRole | None:
        if actor is None:
            raise AuthError("Authentication required.")
        if self.has_global_read(actor):
            return ProjectMembershipRole.OWNER
        membership = self.repository.get_group_membership(
            group_id=group_id,
            user_id=actor.user_id,
        )
        return membership.role if membership is not None else None

    def require_group_read(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        role = self.group_membership_role(group_id, actor)
        if role not in GROUP_READ_ROLES:
            raise PermissionDeniedError("Group access required.")

    def can_group_read(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> bool:
        """Return whether an actor can read a group without raising on denial."""

        if actor is None:
            return False
        return self.group_membership_role(group_id, actor) in GROUP_READ_ROLES

    def require_group_owner(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        if self.has_global_admin(actor):
            return
        role = self.group_membership_role(group_id, actor)
        if role not in GROUP_OWNER_ROLES:
            raise PermissionDeniedError("Group owner access required.")

    def accessible_project_ids(self, actor: AuthContext | None) -> set[UUID] | None:
        if self.has_global_read(actor):
            return None
        if actor is None:
            raise AuthError("Authentication required.")
        direct_memberships = self.query_from_repository(
            loader=lambda repository: repository.query_project_memberships(
                project_id=None,
                user_id=actor.user_id,
                limit=None,
                offset=0,
            ),
        )
        project_ids = {membership.project_id for membership in direct_memberships}
        group_memberships = self.query_from_repository(
            loader=lambda repository: repository.query_group_memberships(
                group_id=None,
                user_id=actor.user_id,
                limit=None,
                offset=0,
            ),
        )
        for group_membership in group_memberships:
            group = self.repository.project_groups.get(group_membership.group_id)
            if group is None:
                continue
            inherits_read = (
                group_membership.role == ProjectMembershipRole.OWNER or group.group_read_all
            )
            if not inherits_read:
                continue
            projects, _ = self.repository.query_projects(
                group_id=group_membership.group_id, limit=None, offset=0
            )
            project_ids.update(project.project_id for project in projects)
        return project_ids

    def membership_role(
        self,
        project_id: UUID,
        actor: AuthContext | None,
        *,
        original_project: Project | None = None,
    ) -> ProjectMembershipRole | None:
        if actor is None:
            raise AuthError("Authentication required.")
        if self.has_global_read(actor):
            return ProjectMembershipRole.OWNER
        membership = self.repository.get_project_membership(
            project_id=project_id,
            user_id=actor.user_id,
        )
        if membership is not None:
            return membership.role
        # A move may grant or remove inherited rights. Check fresh memberships
        # against the original group when authorizing that move.
        project = original_project or self.repository.projects.get(project_id)
        if project is None or project.project_id != project_id or project.group_id is None:
            return None
        group_membership = self.repository.get_group_membership(
            group_id=project.group_id,
            user_id=actor.user_id,
        )
        if group_membership is None:
            return None
        if group_membership.role == ProjectMembershipRole.OWNER:
            return ProjectMembershipRole.OWNER
        group = self.repository.project_groups.get(project.group_id)
        if group is not None and group.group_read_all:
            return ProjectMembershipRole.VIEWER
        return None

    def require_read(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        role = self.membership_role(project_id, actor)
        if role not in PROJECT_READ_ROLES:
            raise PermissionDeniedError("Project access required.")

    def readable_projects_for_user(self, user_id: UUID, project_ids: set[UUID]) -> set[UUID]:
        """Check an account's current grants, independent of the caller's privileges."""

        if not project_ids:
            return set()
        role = self.repository.user_role(user_id)
        if role is None:
            return set()
        actor = AuthContext(user_id=user_id, role=Role(role))
        if len(project_ids) == 1:
            project_id = next(iter(project_ids))
            return {project_id} if self.can_read(project_id, actor=actor) else set()
        accessible = self.accessible_project_ids(actor)
        return project_ids if accessible is None else project_ids & accessible

    def can_read(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> bool:
        """Return whether an actor can read a project without raising on denial."""

        if actor is None:
            return False
        return self.membership_role(project_id, actor) in PROJECT_READ_ROLES

    def require_contributor(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        if self.has_global_write(actor):
            return
        role = self.membership_role(project_id, actor)
        if role not in PROJECT_CONTRIBUTOR_ROLES:
            raise PermissionDeniedError("Project contributor access required.")

    def require_owner(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
        original_project: Project | None = None,
    ) -> None:
        if self.has_global_admin(actor):
            return
        role = self.membership_role(project_id, actor, original_project=original_project)
        if role not in PROJECT_OWNER_ROLES:
            raise PermissionDeniedError("Project owner access required.")
