"""Project domain service."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError

from lab_tracker.auth import AuthContext, require_role
from lab_tracker.errors import AuthError, ConflictError, NotFoundError, ValidationError
from lab_tracker.models import (
    GroupMembership,
    Project,
    ProjectGroup,
    ProjectGroupKind,
    ProjectMembership,
    ProjectMembershipRole,
    ProjectStatus,
    utc_now,
)
from lab_tracker.patching import NOT_PROVIDED, PatchValue, is_provided
from lab_tracker.repository import LabTrackerRepository
from lab_tracker.services.base import BaseService, IdempotentCreateResult, ServiceContext
from lab_tracker.services.goal_link_cleanup import remove_goal_links_to_project_contents
from lab_tracker.services.project_authorization import ProjectAuthorizationPolicy
from lab_tracker.services.record_attribution import record_watermarks
from lab_tracker.services.shared import (
    WRITE_ROLES,
    actor_user_fk,
    actor_user_id,
    ensure_non_empty,
    normalize_client_capture_id,
)


class ProjectService(BaseService):
    def __init__(
        self,
        context: ServiceContext,
        *,
        authorization: ProjectAuthorizationPolicy,
    ) -> None:
        super().__init__(context)
        self.authorization = authorization

    def create_project(
        self,
        name: str,
        description: str = "",
        status: ProjectStatus = ProjectStatus.ACTIVE,
        group_id: UUID | None = None,
        *,
        client_capture_id: str | None = None,
        actor: AuthContext | None = None,
    ) -> Project:
        return self.create_project_result(
            name,
            description,
            status,
            group_id,
            client_capture_id=client_capture_id,
            actor=actor,
        ).entity

    def create_project_result(
        self,
        name: str,
        description: str = "",
        status: ProjectStatus = ProjectStatus.ACTIVE,
        group_id: UUID | None = None,
        *,
        client_capture_id: str | None = None,
        actor: AuthContext | None = None,
    ) -> IdempotentCreateResult[Project]:
        require_role(actor, WRITE_ROLES)
        if group_id is not None:
            self.authorization.require_group_owner(group_id, actor=actor)
            self.get_project_group(group_id)
        ensure_non_empty(name, "name")
        resolved_name = name.strip()
        resolved_description = description.strip()
        creator_id = actor_user_id(actor)
        resolved_client_capture_id = normalize_client_capture_id(client_capture_id)
        if resolved_client_capture_id is not None:
            existing = self._find_client_capture_project(
                resolved_client_capture_id,
                created_by=creator_id,
            )
            if existing is not None:
                self._ensure_matching_capture_project(
                    existing,
                    name=resolved_name,
                    description=resolved_description,
                    status=status,
                    group_id=group_id,
                    client_capture_id=resolved_client_capture_id,
                )
                return IdempotentCreateResult("reused", existing)
        project = Project(
            project_id=uuid4(),
            group_id=group_id,
            name=resolved_name,
            description=resolved_description,
            status=status,
            client_capture_id=resolved_client_capture_id,
            created_by=creator_id,
            created_by_user_id=actor_user_fk(actor, self.repository),
        )
        with self.application_transaction():
            try:
                unit_of_work = (
                    self.recoverable_unit_of_work
                    if resolved_client_capture_id is not None
                    else self.unit_of_work
                )
                with unit_of_work() as repository:
                    if group_id is not None:
                        repository.lock_group_owner_memberships(group_id)
                        self.authorization.require_group_owner(group_id, actor=actor)
                        self.get_project_group(group_id)
                    repository.projects.save(project)
                    # The generic project repository defers its flush until a read;
                    # force it inside this try block so a uniqueness race can be
                    # recovered before request finalization.
                    repository.projects.get(project.project_id)
            except IntegrityError as exc:
                if resolved_client_capture_id is None:
                    raise
                existing = self._find_client_capture_project(
                    resolved_client_capture_id,
                    created_by=creator_id,
                )
                if existing is None:
                    raise
                self._ensure_matching_capture_project(
                    existing,
                    name=resolved_name,
                    description=resolved_description,
                    status=status,
                    group_id=group_id,
                    client_capture_id=resolved_client_capture_id,
                    cause=exc,
                )
                return IdempotentCreateResult("reused", existing)
            if actor is not None and not self.authorization.has_global_admin(actor):
                membership = ProjectMembership(
                    membership_id=uuid4(),
                    project_id=project.project_id,
                    user_id=actor.user_id,
                    role=ProjectMembershipRole.OWNER,
                    created_by=actor_user_id(actor),
                    created_by_user_id=actor_user_fk(actor, self.repository),
                )
                with self.unit_of_work() as repository:
                    repository.project_memberships.save(membership)
        return IdempotentCreateResult("created", project)

    def _find_client_capture_project(
        self,
        client_capture_id: str,
        *,
        created_by: str | None,
    ) -> Project | None:
        projects = self.query_from_repository(
            loader=lambda repository: repository.query_projects(
                client_capture_id=client_capture_id,
                created_by=created_by,
                limit=1,
                offset=0,
            ),
        )
        return projects[0] if projects else None

    @staticmethod
    def _ensure_matching_capture_project(
        existing: Project,
        *,
        name: str,
        description: str,
        status: ProjectStatus,
        group_id: UUID | None,
        client_capture_id: str,
        cause: Exception | None = None,
    ) -> None:
        supplied = {
            "name": name,
            "description": description,
            "status": status,
            "group_id": group_id,
        }
        stored = {
            "name": existing.name,
            "description": existing.description,
            "status": existing.status,
            "group_id": existing.group_id,
        }
        conflicts = [field for field, value in supplied.items() if stored[field] != value]
        if conflicts:
            error = ConflictError(
                "Project client_capture_id "
                f"{client_capture_id!r} was already used with different "
                f"field(s): {', '.join(conflicts)}."
            )
            if cause is not None:
                raise error from cause
            raise error

    def get_project(self, project_id: UUID) -> Project:
        return self.get_from_repository(
            entity_id=project_id,
            label="Project",
            loader=lambda repository: repository.projects.get(project_id),
        )

    def get_project_for_read(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> Project:
        project = self.get_project(project_id)
        if not self.authorization.can_read(project.project_id, actor=actor):
            raise NotFoundError("Project does not exist.")
        return project

    def list_projects(self) -> list[Project]:
        return self.list_from_repository(
            loader=lambda repository: repository.projects.list(),
        )

    def update_project(
        self,
        project_id: UUID,
        *,
        name: PatchValue[str | None] = NOT_PROVIDED,
        description: PatchValue[str | None] = NOT_PROVIDED,
        status: PatchValue[ProjectStatus | None] = NOT_PROVIDED,
        group_id: PatchValue[UUID | None] = NOT_PROVIDED,
        actor: AuthContext | None = None,
    ) -> Project:
        self.authorization.require_owner(project_id, actor=actor)
        project = self.get_project(project_id)
        before = project.model_copy(deep=True)
        if is_provided(group_id) and group_id != project.group_id:
            # Group owners inherit owner access for PI oversight, so moving a
            # project out of its group needs the current group's consent just as
            # moving it into a group needs the target group's.
            if project.group_id is not None:
                self.authorization.require_group_owner(project.group_id, actor=actor)
            if group_id is not None:
                self.authorization.require_group_owner(group_id, actor=actor)
                self.get_project_group(group_id)
            project.group_id = group_id
        if is_provided(name):
            if name is None:
                raise ValidationError("name must not be null.")
            ensure_non_empty(name, "name")
            project.name = name.strip()
        if is_provided(description):
            if description is None:
                raise ValidationError("description must not be null.")
            project.description = description.strip()
        if is_provided(status):
            if status is None:
                raise ValidationError("status must not be null.")
            project.status = status
        if project == before:
            return project
        project.updated_at = utc_now()
        with self.unit_of_work() as repository:
            affected = (
                self._group_user_ids(before.group_id)
                if before.group_id is not None and before.group_id != project.group_id
                else set()
            )
            with self._guard_access_loss(affected, {project_id}):
                if not repository.projects.update_if_current(
                    project, expected_updated_at=before.updated_at
                ):
                    raise ConflictError("Project changed or was deleted. Refresh before editing.")
                # A revoked membership does not change the project version.
                self.authorization.require_owner(project_id, actor=actor, original_project=before)
                if before.group_id != project.group_id:
                    for group in (before.group_id, project.group_id):
                        if group is not None:
                            self.authorization.require_group_owner(group, actor=actor)
        return project

    def delete_project(self, project_id: UUID, *, actor: AuthContext | None = None) -> Project:
        self.authorization.require_owner(project_id, actor=actor)
        with self.unit_of_work() as repository:
            # Direct API calls also need to see a move or demotion that
            # finished while deletion was waiting for the project.
            repository.lock_project_owner_memberships(project_id)
            project = self.get_project(project_id)
            self.authorization.require_owner(project_id, actor=actor)
            if project.group_id is not None:
                # Deleting a grouped project removes it from group oversight too.
                self.authorization.require_group_owner(project.group_id, actor=actor)
            remove_goal_links_to_project_contents(repository, project_id=project_id)
            repository.projects.delete(project_id)
        return project

    def create_project_group(
        self,
        name: str,
        description: str = "",
        kind: ProjectGroupKind = ProjectGroupKind.LAB,
        group_read_all: bool = False,
        *,
        actor: AuthContext | None = None,
    ) -> ProjectGroup:
        require_role(actor, WRITE_ROLES)
        ensure_non_empty(name, "name")
        group = ProjectGroup(
            group_id=uuid4(),
            name=name.strip(),
            description=description.strip(),
            kind=kind,
            group_read_all=group_read_all,
            created_by=actor_user_id(actor),
            created_by_user_id=actor_user_fk(actor, self.repository),
        )
        with self.application_transaction():
            with self.unit_of_work() as repository:
                repository.project_groups.save(group)
                repository.project_groups.get(group.group_id)
            if actor is not None and not self.authorization.has_global_admin(actor):
                membership = GroupMembership(
                    membership_id=uuid4(),
                    group_id=group.group_id,
                    user_id=actor.user_id,
                    role=ProjectMembershipRole.OWNER,
                    created_by=actor_user_id(actor),
                    created_by_user_id=actor_user_fk(actor, self.repository),
                )
                with self.unit_of_work() as repository:
                    repository.group_memberships.save(membership)
        return group

    def get_project_group(self, group_id: UUID) -> ProjectGroup:
        return self.get_from_repository(
            entity_id=group_id,
            label="Project group",
            loader=lambda repository: repository.project_groups.get(group_id),
        )

    def get_project_group_for_read(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> ProjectGroup:
        group = self.get_project_group(group_id)
        if not self.authorization.can_group_read(group_id, actor=actor):
            raise NotFoundError("Project group does not exist.")
        return group

    def list_project_groups(
        self,
        *,
        actor: AuthContext | None = None,
    ) -> list[ProjectGroup]:
        if self.authorization.has_global_read(actor):
            return self.list_from_repository(
                loader=lambda repository: repository.project_groups.list(),
            )
        if actor is None:
            raise AuthError("Authentication required.")
        memberships = self.query_from_repository(
            loader=lambda repository: repository.query_group_memberships(
                user_id=actor.user_id,
                limit=None,
                offset=0,
            ),
        )
        groups = [
            group
            for membership in memberships
            if (group := self.repository.project_groups.get(membership.group_id)) is not None
        ]
        return sorted(groups, key=lambda item: (item.created_at, item.group_id))

    def update_project_group(
        self,
        group_id: UUID,
        *,
        name: PatchValue[str | None] = NOT_PROVIDED,
        description: PatchValue[str | None] = NOT_PROVIDED,
        kind: PatchValue[ProjectGroupKind | None] = NOT_PROVIDED,
        group_read_all: PatchValue[bool | None] = NOT_PROVIDED,
        actor: AuthContext | None = None,
    ) -> ProjectGroup:
        self.authorization.require_group_owner(group_id, actor=actor)
        group = self.get_project_group(group_id)
        before = group.model_copy(deep=True)
        if is_provided(name):
            if name is None:
                raise ValidationError("name must not be null.")
            ensure_non_empty(name, "name")
            group.name = name.strip()
        if is_provided(description):
            if description is None:
                raise ValidationError("description must not be null.")
            group.description = description.strip()
        if is_provided(kind):
            if kind is None:
                raise ValidationError("kind must not be null.")
            group.kind = kind
        if is_provided(group_read_all):
            if group_read_all is None:
                raise ValidationError("group_read_all must not be null.")
            group.group_read_all = group_read_all
        if group == before:
            return group
        group.updated_at = utc_now()
        with self.unit_of_work() as repository:
            guard = (
                self._guard_access_loss(
                    self._group_user_ids(group_id), self._project_ids_for_group(group_id)
                )
                if before.group_read_all and not group.group_read_all
                else nullcontext()
            )
            with guard:
                if not repository.project_groups.update_if_current(
                    group, expected_updated_at=before.updated_at
                ):
                    raise ConflictError("Group changed or was deleted. Refresh before editing.")
                # Membership changes do not bump the group's timestamp. Once
                # the write has acquired its lock, recheck ownership before
                # committing and hold the owner rows through commit.
                if not self.authorization.has_global_admin(actor):
                    repository.lock_group_owner_memberships(group_id)
                    self.authorization.require_group_owner(group_id, actor=actor)
        return group

    def delete_project_group(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> ProjectGroup:
        self.authorization.require_group_owner(group_id, actor=actor)
        with self.unit_of_work() as repository:
            repository.lock_group_owner_memberships(group_id)
            self.authorization.require_group_owner(group_id, actor=actor)
            group = self.get_project_group(group_id)
            # projects.group_id is ON DELETE SET NULL, so deleting a group with
            # children would silently strip their group-inherited owner access.
            _, child_count = repository.query_projects(group_id=group_id, limit=0)
            if child_count:
                raise ValidationError(
                    f"Group cannot be deleted while it contains {child_count} project(s); "
                    "move or delete them first."
                )
            repository.project_groups.delete(group_id)
        return group

    def get_project_membership(self, membership_id: UUID) -> ProjectMembership:
        return self.get_from_repository(
            entity_id=membership_id,
            label="Project membership",
            loader=lambda repository: repository.project_memberships.get(membership_id),
        )

    def get_project_membership_for_user(
        self,
        project_id: UUID,
        user_id: UUID,
    ) -> ProjectMembership | None:
        return self.repository.get_project_membership(
            project_id=project_id,
            user_id=user_id,
        )

    def get_group_membership(self, membership_id: UUID) -> GroupMembership:
        return self.get_from_repository(
            entity_id=membership_id,
            label="Group membership",
            loader=lambda repository: repository.group_memberships.get(membership_id),
        )

    def get_group_membership_for_user(
        self,
        group_id: UUID,
        user_id: UUID,
    ) -> GroupMembership | None:
        return self.repository.get_group_membership(
            group_id=group_id,
            user_id=user_id,
        )

    def list_group_memberships(
        self,
        *,
        group_id: UUID | None = None,
        user_id: UUID | None = None,
        actor: AuthContext | None = None,
    ) -> list[GroupMembership]:
        if group_id is not None:
            self.authorization.require_group_owner(group_id, actor=actor)
        memberships = self.query_from_repository(
            loader=lambda repository: repository.query_group_memberships(
                group_id=group_id,
                user_id=user_id,
                limit=None,
                offset=0,
            ),
        )
        return sorted(memberships, key=lambda item: (item.group_id, item.created_at))

    def upsert_group_membership(
        self,
        group_id: UUID,
        user_id: UUID,
        role: ProjectMembershipRole,
        *,
        actor: AuthContext | None = None,
    ) -> GroupMembership:
        self.authorization.require_group_owner(group_id, actor=actor)
        self.get_project_group(group_id)
        with self.unit_of_work() as repository:
            repository.lock_group_owner_memberships(group_id)
            self.authorization.require_group_owner(group_id, actor=actor)
            existing = repository.get_group_membership(group_id=group_id, user_id=user_id)
            if existing is None:
                membership = GroupMembership(
                    membership_id=uuid4(),
                    group_id=group_id,
                    user_id=user_id,
                    role=role,
                    created_by=actor_user_id(actor),
                    created_by_user_id=actor_user_fk(actor, self.repository),
                )
                repository.group_memberships.save(membership)
            else:
                if existing.role == role:
                    return existing
                membership = self._change_group_membership_role(
                    repository,
                    existing,
                    role,
                )
            saved = repository.group_memberships.get(membership.membership_id)
        return saved or membership

    def update_group_membership(
        self,
        group_id: UUID,
        user_id: UUID,
        role: ProjectMembershipRole,
        *,
        actor: AuthContext | None = None,
    ) -> GroupMembership:
        """Change an existing member's role; never adds a new member."""

        self.authorization.require_group_owner(group_id, actor=actor)
        self.get_project_group(group_id)
        with self.unit_of_work() as repository:
            repository.lock_group_owner_memberships(group_id)
            self.authorization.require_group_owner(group_id, actor=actor)
            existing = repository.get_group_membership(group_id=group_id, user_id=user_id)
            if existing is None:
                raise NotFoundError("Group membership does not exist.")
            if existing.role == role:
                return existing
            membership = self._change_group_membership_role(repository, existing, role)
            saved = repository.group_memberships.get(membership.membership_id)
        return saved or membership

    def _change_group_membership_role(
        self,
        repository: LabTrackerRepository,
        membership: GroupMembership,
        role: ProjectMembershipRole,
    ) -> GroupMembership:
        if membership.role == ProjectMembershipRole.OWNER:
            self._require_group_keeps_owner(repository, membership.group_id)
        projects = (
            self._project_ids_for_group(membership.group_id)
            if membership.role == ProjectMembershipRole.OWNER
            else set()
        )
        with self._guard_access_loss({membership.user_id}, projects):
            membership.role = role
            membership.updated_at = utc_now()
            repository.group_memberships.save(membership)
        return membership

    def delete_group_membership(
        self,
        group_id: UUID,
        user_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> GroupMembership:
        self.authorization.require_group_owner(group_id, actor=actor)
        with self.unit_of_work() as repository:
            repository.lock_group_owner_memberships(group_id)
            self.authorization.require_group_owner(group_id, actor=actor)
            membership = repository.get_group_membership(group_id=group_id, user_id=user_id)
            if membership is None:
                raise NotFoundError("Group membership does not exist.")
            if membership.role == ProjectMembershipRole.OWNER:
                self._require_group_keeps_owner(repository, group_id)
            project_ids = self._project_ids_for_group(group_id)
            with self._guard_access_loss({user_id}, project_ids):
                repository.group_memberships.delete(membership.membership_id)
        return membership

    @staticmethod
    def _require_group_keeps_owner(repository: LabTrackerRepository, group_id: UUID) -> None:
        """Check the count while holding the group's membership lock."""
        memberships, _ = repository.query_group_memberships(
            group_id=group_id,
            limit=None,
            offset=0,
        )
        owner_count = sum(
            1 for item in memberships if item.role == ProjectMembershipRole.OWNER
        )
        if owner_count <= 1:
            raise ValidationError("Groups must keep at least one owner.")

    def _lock_group_projects(
        self, repository: LabTrackerRepository, group_id: UUID, actor: AuthContext | None
    ) -> list[Project]:
        repository.lock_group_owner_memberships(group_id)
        self.authorization.require_group_owner(group_id, actor=actor)
        projects, _ = repository.query_projects(group_id=group_id, limit=None, offset=0)
        for project in sorted(projects, key=lambda item: item.project_id):
            repository.lock_project_owner_memberships(project.project_id)
            current = repository.projects.get(project.project_id)
            if current is None or current.group_id != group_id:
                raise ConflictError("Group projects changed. Refresh before editing.")
        return projects

    def upsert_group_project_memberships(
        self,
        group_id: UUID,
        user_id: UUID,
        role: ProjectMembershipRole,
        *,
        actor: AuthContext | None = None,
    ) -> list[ProjectMembership]:
        self.authorization.require_group_owner(group_id, actor=actor)
        self.get_project_group(group_id)
        memberships: list[ProjectMembership] = []
        with self.unit_of_work() as repository:
            sole_owner_project_ids: list[UUID] = []
            for project in self._lock_group_projects(repository, group_id, actor):
                existing = repository.get_project_membership(
                    project_id=project.project_id,
                    user_id=user_id,
                )
                if existing is None:
                    membership = ProjectMembership(
                        membership_id=uuid4(),
                        project_id=project.project_id,
                        user_id=user_id,
                        role=role,
                        created_by=actor_user_id(actor),
                        created_by_user_id=actor_user_fk(actor, self.repository),
                    )
                else:
                    membership = existing
                    if (
                        membership.role == ProjectMembershipRole.OWNER
                        and role != membership.role
                        and self._project_owner_count(repository, project.project_id) <= 1
                    ):
                        sole_owner_project_ids.append(project.project_id)
                        continue
                    membership.role = role
                    membership.updated_at = utc_now()
                if sole_owner_project_ids:
                    continue
                repository.project_memberships.save(membership)
                saved = repository.project_memberships.get(membership.membership_id)
                memberships.append(saved or membership)
            if sole_owner_project_ids:
                project_list = ", ".join(str(project_id) for project_id in sole_owner_project_ids)
                raise ValidationError(
                    f"Cannot demote the last owner from projects: {project_list}."
                )
        return memberships

    def delete_group_project_memberships(
        self,
        group_id: UUID,
        user_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> list[ProjectMembership]:
        self.authorization.require_group_owner(group_id, actor=actor)
        self.get_project_group(group_id)
        memberships: list[ProjectMembership] = []
        sole_owner_project_ids: list[UUID] = []
        with self.unit_of_work() as repository:
            for project in self._lock_group_projects(repository, group_id, actor):
                membership = repository.get_project_membership(
                    project_id=project.project_id,
                    user_id=user_id,
                )
                if membership is None:
                    continue
                if (
                    membership.role == ProjectMembershipRole.OWNER
                    and self._project_owner_count(repository, project.project_id) <= 1
                ):
                    sole_owner_project_ids.append(project.project_id)
                    continue
                memberships.append(membership)
            if sole_owner_project_ids:
                project_list = ", ".join(str(project_id) for project_id in sole_owner_project_ids)
                raise ValidationError(
                    f"Cannot remove the last owner from projects: {project_list}."
                )
            project_ids = {membership.project_id for membership in memberships}
            with self._guard_access_loss({user_id}, project_ids):
                for membership in memberships:
                    repository.project_memberships.delete(membership.membership_id)
        return memberships

    def list_project_memberships(
        self,
        *,
        project_id: UUID | None = None,
        user_id: UUID | None = None,
    ) -> list[ProjectMembership]:
        memberships = self.query_from_repository(
            loader=lambda repository: repository.query_project_memberships(
                project_id=project_id,
                user_id=user_id,
                limit=None,
                offset=0,
            ),
        )
        return sorted(memberships, key=lambda item: (item.project_id, item.created_at))

    def upsert_project_membership(
        self,
        project_id: UUID,
        user_id: UUID,
        role: ProjectMembershipRole,
        *,
        actor: AuthContext | None = None,
    ) -> ProjectMembership:
        self.authorization.require_owner(project_id, actor=actor)
        self.get_project(project_id)
        with self.unit_of_work() as repository:
            repository.lock_project_owner_memberships(project_id)
            self.authorization.require_owner(project_id, actor=actor)
            membership = repository.get_project_membership(
                project_id=project_id,
                user_id=user_id,
            )
            if membership is None:
                membership = ProjectMembership(
                    membership_id=uuid4(),
                    project_id=project_id,
                    user_id=user_id,
                    role=role,
                    created_by=actor_user_id(actor),
                    created_by_user_id=actor_user_fk(actor, self.repository),
                )
            else:
                membership = self._update_existing_project_membership_role(
                    repository,
                    project_id=project_id,
                    membership=membership,
                    role=role,
                )
            repository.project_memberships.save(membership)
        return membership

    def update_project_membership(
        self,
        project_id: UUID,
        user_id: UUID,
        role: ProjectMembershipRole,
        *,
        actor: AuthContext | None = None,
    ) -> ProjectMembership:
        self.authorization.require_owner(project_id, actor=actor)
        self.get_project(project_id)
        with self.unit_of_work() as repository:
            repository.lock_project_owner_memberships(project_id)
            self.authorization.require_owner(project_id, actor=actor)
            membership = repository.get_project_membership(
                project_id=project_id,
                user_id=user_id,
            )
            if membership is None:
                raise NotFoundError("Project membership does not exist.")
            membership = self._update_existing_project_membership_role(
                repository,
                project_id=project_id,
                membership=membership,
                role=role,
            )
            repository.project_memberships.save(membership)
        return membership

    def delete_project_membership(
        self,
        project_id: UUID,
        user_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> ProjectMembership:
        self.authorization.require_owner(project_id, actor=actor)
        with self.unit_of_work() as repository:
            repository.lock_project_owner_memberships(project_id)
            self.authorization.require_owner(project_id, actor=actor)
            membership = repository.get_project_membership(
                project_id=project_id,
                user_id=user_id,
            )
            if membership is None:
                raise NotFoundError("Project membership does not exist.")
            if (
                membership.role == ProjectMembershipRole.OWNER
                and self._project_owner_count(repository, project_id) <= 1
            ):
                raise ValidationError("Projects must keep at least one owner.")
            with self._guard_access_loss({user_id}, {project_id}):
                repository.project_memberships.delete(membership.membership_id)
        return membership

    @staticmethod
    def _project_owner_count(repository, project_id: UUID) -> int:  # noqa: ANN001
        memberships, _ = repository.query_project_memberships(
            project_id=project_id,
            limit=None,
            offset=0,
        )
        return sum(
            1 for membership in memberships if membership.role == ProjectMembershipRole.OWNER
        )

    def _update_existing_project_membership_role(
        self,
        repository,  # noqa: ANN001
        *,
        project_id: UUID,
        membership: ProjectMembership,
        role: ProjectMembershipRole,
    ) -> ProjectMembership:
        if membership.role == role:
            return membership
        if (
            membership.role == ProjectMembershipRole.OWNER
            and self._project_owner_count(repository, project_id) <= 1
        ):
            raise ValidationError("Projects must keep at least one owner.")
        membership.role = role
        membership.updated_at = utc_now()
        return membership

    def _project_ids_for_group(self, group_id: UUID) -> set[UUID]:
        projects, _ = self.repository.query_projects(
            group_id=group_id,
            limit=None,
            offset=0,
        )
        return {project.project_id for project in projects}

    def _group_user_ids(self, group_id: UUID) -> set[UUID]:
        members, _ = self.repository.query_group_memberships(
            group_id=group_id, limit=None, offset=0
        )
        return {member.user_id for member in members}

    @contextmanager
    def _guard_access_loss(self, user_ids: set[UUID], project_ids: set[UUID]) -> Iterator[None]:
        """Roll back the change if it takes away the last grant before handoff."""

        readable = self.authorization.readable_projects_for_user
        before = {user_id: readable(user_id, project_ids) for user_id in user_ids if project_ids}
        yield
        for user_id, previously_readable in before.items():
            lost = previously_readable - readable(user_id, previously_readable)
            if lost:
                self._ensure_offboarding_records_released(user_id, lost)

    def _ensure_offboarding_records_released(
        self,
        user_id: UUID,
        candidate_project_ids: set[UUID],
    ) -> None:
        """Reject revoking access while attributed records lack a fresh export.

        A project's attributed records count as released only when an export
        event covering that project was generated at or after the latest
        creation or update of any of those records; an older export misses
        records written after it. Reassignment releases records by moving
        their attribution away from the user.
        """

        records = self.repository.records_attributed_to_user(
            user_id=user_id, project_ids=candidate_project_ids
        )
        changes = record_watermarks(records, self.repository)
        if not changes:
            return
        export_events, _ = self.repository.query_record_export_events(
            user_id=user_id,
            limit=None,
            offset=0,
        )
        unreleased_project_ids = {
            project_id
            for project_id, last_changed_at in changes.items()
            if not any(
                project_id in event.project_ids and event.created_at >= last_changed_at
                for event in export_events
            )
        }
        if not unreleased_project_ids:
            return
        project_list = ", ".join(
            str(project_id) for project_id in sorted(unreleased_project_ids)
        )
        raise ValidationError(
            "Export or reassign this user's records before revoking membership "
            f"for projects: {project_list}."
        )

    def accessible_project_ids(self, actor: AuthContext | None) -> set[UUID] | None:
        return self.authorization.accessible_project_ids(actor)

    def project_membership_role(
        self,
        project_id: UUID,
        actor: AuthContext | None,
    ) -> ProjectMembershipRole | None:
        return self.authorization.membership_role(project_id, actor)

    def group_membership_role(
        self,
        group_id: UUID,
        actor: AuthContext | None,
    ) -> ProjectMembershipRole | None:
        return self.authorization.group_membership_role(group_id, actor)

    def require_project_read(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        self.authorization.require_read(project_id, actor=actor)

    def require_project_contributor(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        self.authorization.require_contributor(project_id, actor=actor)

    def require_project_owner(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        self.authorization.require_owner(project_id, actor=actor)

    def require_group_read(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        self.authorization.require_group_read(group_id, actor=actor)

    def require_group_owner(
        self,
        group_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> None:
        self.authorization.require_group_owner(group_id, actor=actor)
