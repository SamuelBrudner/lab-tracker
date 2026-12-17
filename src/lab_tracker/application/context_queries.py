"""Typed application queries that assemble cross-aggregate read models."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy.orm import Session as OrmSession

from lab_tracker.artifact_resolution import (
    GitStoreResolutionTarget,
    HttpStoreResolutionTarget,
    PreparedArtifactResolutionTarget,
    RcloneStoreResolutionTarget,
    ResolvedArtifact,
    ResolverRegistry,
    git_store_resolution_target,
    http_store_resolution_target,
    rclone_store_resolution_target,
    resolver_registry_for_prepared_target,
    sanitize_artifact_resolution_result,
    snapshot_artifact_resolution_identity,
    unresolved,
)
from lab_tracker.artifact_resolution_limits import (
    ArtifactContentBounds,
    ArtifactContentBoundsError,
)
from lab_tracker.auth import AuthContext
from lab_tracker.capture_client_release import server_release
from lab_tracker.config import Settings
from lab_tracker.coverage_query import project_coverage_report
from lab_tracker.decision_context import JsonObject, build_decision_context
from lab_tracker.decision_context_query import (
    DecisionContextRepository,
    RepositoryDecisionContextReader,
)
from lab_tracker.errors import NotFoundError, ValidationError
from lab_tracker.git_store_locator import (
    PinnedGitPath,
    canonical_git_store_uri,
)
from lab_tracker.graph_query import GraphQueryService
from lab_tracker.local_store_locator import (
    PortableStorePath,
    canonical_store_uri,
    is_valid_store_name,
    parse_canonical_store_authority,
)
from lab_tracker.models import (
    Analysis,
    Claim,
    Dataset,
    DataStore,
    EntityType,
    ExplorationNode,
    ExternalArtifactReference,
    Goal,
    GoalLink,
    GraphChangeSet,
    Project,
    ProjectCoverageReport,
    ProjectStatus,
    Question,
    StoreCapability,
    StoreKind,
    SupervisionEdge,
    UsageEventResourceType,
    UsageEventVerb,
)
from lab_tracker.portfolio_query import portfolio_summary_groups
from lab_tracker.project_graph import build_project_graph
from lab_tracker.provenance import (
    CurationIndex,
    build_analysis_provenance_document,
    build_claim_provenance_document,
    build_dataset_provenance_document,
    curation_index,
)
from lab_tracker.provenance_supervision import build_with_people_supervision
from lab_tracker.rclone_store_definition import is_rclone_store_kind
from lab_tracker.schemas import (
    AssistantDecisionContextRequest,
    GraphNeighborhoodRead,
    GraphOverviewRead,
    GraphSearchRead,
    GraphTraversalDirection,
    PortfolioProjectGroupSummary,
    ProjectGraphRead,
    ProjectGraphView,
    SearchResults,
)
from lab_tracker.services.record_export_service import exploration_node_matches_records
from lab_tracker.store_authority_use import (
    DetachedStoreAuthorityBinding,
    StoreAuthoritySnapshotProvider,
    StoreAuthorityUseProof,
    detach_store_authority_binding,
    revalidate_store_authority_binding,
)

from .types import Page

_SEARCH_INCLUDE_KINDS = frozenset({"questions", "notes"})

ExternalArtifactEntityType = Literal["analysis", "claim", "dataset"]


@dataclass(frozen=True)
class PreparedExternalArtifactResolution:
    """A caller-visible handle for a database-free resolution plan.

    ``target`` is an inspectable detached view, never the dispatch authority.
    Resolution consumes a separate private record created while the authorized
    request scope is open, releases that scope, then invokes an external resolver.
    """

    entity_type: ExternalArtifactEntityType
    entity_id: UUID
    artifact_index: int
    target: PreparedArtifactResolutionTarget
    max_bytes: int
    byte_range: tuple[int, int] | None
    _authorization: object | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedRemoteStoreResolutionPlan:
    """Pure detached inputs that are not yet a host-I/O capability."""

    binding: DetachedStoreAuthorityBinding
    logical_reference: ExternalArtifactReference
    locator: PortableStorePath | PinnedGitPath
    required_capabilities: tuple[StoreCapability, ...]
    unavailable_result: ResolvedArtifact


@dataclass(frozen=True, slots=True, repr=False)
class _PreparedExternalArtifactResolutionRecord:
    """Private detached authority consumed instead of caller-visible plan data."""

    entity_type: ExternalArtifactEntityType
    entity_id: UUID
    artifact_index: int
    materialized: (
        PreparedArtifactResolutionTarget | _PreparedRemoteStoreResolutionPlan
    )
    max_bytes: int
    byte_range: tuple[int, int] | None


class ContextDataStoreLookup(Protocol):
    def get_by_name(self, project_id: UUID, name: str) -> DataStore | None: ...


class ContextAccess(Protocol):
    """Domain reads and authorization needed by cross-aggregate queries."""

    def accessible_project_ids(self, actor: AuthContext | None) -> set[UUID] | None: ...

    def require_project_read(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None,
    ) -> None: ...

    def get_project(self, project_id: UUID) -> Project: ...

    def get_project_for_read(
        self,
        project_id: UUID,
        *,
        actor: AuthContext | None,
    ) -> Project: ...

    def get_dataset(self, dataset_id: UUID) -> Dataset: ...

    def get_dataset_for_read(
        self,
        dataset_id: UUID,
        *,
        actor: AuthContext | None,
    ) -> Dataset: ...

    def get_analysis(self, analysis_id: UUID) -> Analysis: ...

    def get_analysis_for_read(
        self,
        analysis_id: UUID,
        *,
        actor: AuthContext | None,
    ) -> Analysis: ...

    def get_claim(self, claim_id: UUID) -> Claim: ...

    def get_claim_for_read(
        self,
        claim_id: UUID,
        *,
        actor: AuthContext | None,
    ) -> Claim: ...

    def get_question(self, question_id: UUID) -> Question: ...

    def get_goal(self, goal_id: UUID) -> Goal: ...

    def get_graph_change_set(self, change_set_id: UUID) -> GraphChangeSet: ...

    def require_goal_read(
        self,
        goal: Goal,
        *,
        actor: AuthContext | None,
    ) -> set[UUID]: ...

    def record_usage_event(
        self,
        *,
        verb: UsageEventVerb | str,
        resource_type: UsageEventResourceType | str,
        project_id: UUID | None,
        actor: AuthContext | None,
        result_count: int | None,
    ) -> None: ...


class ContextRepository(DecisionContextRepository, Protocol):
    """Repository roles used directly or by delegated context projections."""

    @property
    def data_stores(self) -> ContextDataStoreLookup: ...

    def query_supervision_edges(
        self,
        *,
        supervisee_user_ids: set[UUID] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[SupervisionEdge], int]: ...

    def query_goals(
        self,
        *,
        project_id: UUID,
        accessible_project_ids: set[UUID] | None = None,
        limit: int | None,
        offset: int,
    ) -> tuple[list[Goal], int]: ...

    def query_goal_links(
        self,
        *,
        goal_id: UUID | None = None,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        link_status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[GoalLink], int]: ...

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
    ) -> tuple[list[ExplorationNode], int]: ...


@dataclass(frozen=True)
class ContextQueries:
    """Cross-aggregate reads hidden behind a typed application boundary."""

    api: ContextAccess
    repository: ContextRepository
    session: OrmSession
    release_read_scope: Callable[[], None]
    resolver_registry: ResolverRegistry | None = None
    store_authority_snapshot_provider: StoreAuthoritySnapshotProvider | None = None
    # Needed only by reads that describe the running server (coverage's release).
    settings: Settings | None = None
    _prepared_external_artifact_resolutions: dict[
        object, _PreparedExternalArtifactResolutionRecord
    ] = field(default_factory=dict, init=False, repr=False, compare=False)
    _prepared_external_artifact_resolution_lock: Lock = field(
        default_factory=Lock,
        init=False,
        repr=False,
        compare=False,
    )

    def decision_context(
        self,
        payload: AssistantDecisionContextRequest,
        *,
        actor: AuthContext,
    ) -> JsonObject:
        accessible_project_ids = self.api.accessible_project_ids(actor)
        resolved_project_id = payload.project_id
        if resolved_project_id is not None:
            self.api.require_project_read(resolved_project_id, actor=actor)
        elif accessible_project_ids is not None and len(accessible_project_ids) == 1:
            resolved_project_id = next(iter(accessible_project_ids))
        reader = RepositoryDecisionContextReader(
            self.repository,
            accessible_project_ids=accessible_project_ids,
        )
        return build_decision_context(
            reader,
            task_kind=payload.task_kind,
            query=payload.query,
            project_id=str(resolved_project_id) if resolved_project_id else None,
            question_id=str(payload.question_id) if payload.question_id else None,
            dataset_id=str(payload.dataset_id) if payload.dataset_id else None,
            analysis_id=str(payload.analysis_id) if payload.analysis_id else None,
            claim_id=str(payload.claim_id) if payload.claim_id else None,
            visualization_id=(
                str(payload.visualization_id) if payload.visualization_id else None
            ),
            created_by=str(payload.created_by) if payload.created_by else None,
            since=payload.since,
            until=payload.until,
            limit=payload.limit,
        )

    def portfolio_summary(
        self,
        *,
        actor: AuthContext,
        status: ProjectStatus | None,
        limit: int,
        offset: int,
    ) -> Page[PortfolioProjectGroupSummary]:
        groups, total = portfolio_summary_groups(
            self.session,
            accessible_project_ids=self.api.accessible_project_ids(actor),
            status=status,
            limit=limit,
            offset=offset,
        )
        return Page(items=groups, total=total)

    def project_graph(
        self,
        project_id: UUID,
        *,
        actor: AuthContext,
        view: ProjectGraphView,
    ) -> ProjectGraphRead:
        project = self.api.get_project_for_read(project_id, actor=actor)
        return build_project_graph(
            self.repository,
            project.project_id,
            view=view,
            accessible_project_ids=self.api.accessible_project_ids(actor),
        )

    def _graph_query(self, actor: AuthContext) -> GraphQueryService:
        return GraphQueryService(
            self.session, accessible_project_ids=self.api.accessible_project_ids(actor)
        )

    def graph_overview(
        self,
        project_id: UUID,
        *,
        actor: AuthContext,
    ) -> GraphOverviewRead:
        project = self.api.get_project_for_read(project_id, actor=actor)
        return self._graph_query(actor).overview(project)

    def project_coverage(
        self,
        project_id: UUID,
        *,
        actor: AuthContext,
    ) -> ProjectCoverageReport:
        # Same opaque missing/inaccessible boundary as the graph overview.
        project = self.api.get_project_for_read(project_id, actor=actor)
        if self.settings is None:
            raise RuntimeError("ContextQueries.settings is required to report coverage")
        return project_coverage_report(
            self.session,
            project.project_id,
            server=server_release(self.settings),
        )

    def search_graph(
        self,
        project_id: UUID,
        *,
        actor: AuthContext,
        query: str,
        entity_types: list[str] | None,
        statuses: list[str] | None,
        limit: int,
        offset: int,
    ) -> GraphSearchRead:
        project = self.api.get_project_for_read(project_id, actor=actor)
        return self._graph_query(actor).search(
            project,
            query=query,
            entity_types=entity_types,
            statuses=statuses,
            limit=limit,
            offset=offset,
        )

    def graph_neighborhood(
        self,
        project_id: UUID,
        *,
        actor: AuthContext,
        anchor_type: str,
        anchor_id: UUID,
        direction: GraphTraversalDirection,
        relationships: list[str] | None,
        node_types: list[str] | None,
        depth: int,
        max_nodes: int,
        max_edges: int,
        include_anchor_content: bool,
    ) -> GraphNeighborhoodRead:
        project = self.api.get_project_for_read(project_id, actor=actor)
        return self._graph_query(actor).neighborhood(
            project,
            anchor_type=anchor_type,
            anchor_id=anchor_id,
            direction=direction,
            relationships=relationships,
            node_types=node_types,
            depth=depth,
            max_nodes=max_nodes,
            max_edges=max_edges,
            include_anchor_content=include_anchor_content,
        )

    def dataset_provenance(
        self,
        dataset_id: UUID,
        *,
        actor: AuthContext,
        base_url: str,
    ) -> dict[str, object]:
        dataset = self.api.get_dataset_for_read(dataset_id, actor=actor)
        questions = self._sidecar_questions(link.question_id for link in dataset.question_links)
        target_map = {EntityType.DATASET: {dataset.dataset_id}}
        exploration_nodes = self._sidecar_exploration_nodes(dataset.project_id, target_map)
        goals, goal_links = self._sidecar_goal_links(target_map)
        curation = self._sidecar_curation([dataset, *questions, *exploration_nodes, *goals])
        return build_with_people_supervision(
            self.repository,
            lambda supervision_edges: build_dataset_provenance_document(
                base_url,
                dataset,
                supervision_edges=supervision_edges,
                questions=questions,
                exploration_nodes=exploration_nodes,
                goals=goals,
                goal_links=goal_links,
                curation=curation,
            ),
        )

    def analysis_provenance(
        self,
        analysis_id: UUID,
        *,
        actor: AuthContext,
        base_url: str,
    ) -> dict[str, object]:
        analysis = self.api.get_analysis_for_read(analysis_id, actor=actor)
        datasets = [
            self.api.get_dataset(dataset_id) for dataset_id in analysis.dataset_ids
        ]
        claims, _ = self.repository.query_claims(
            analysis_id=analysis_id,
            limit=None,
            offset=0,
        )
        claim_ids = {claim.claim_id for claim in claims}
        claim_edges, _ = self.repository.query_claim_edges(
            project_id=analysis.project_id,
            limit=None,
            offset=0,
        )
        claim_edges = [edge for edge in claim_edges if edge.claim_id in claim_ids]
        visualizations, _ = self.repository.query_visualizations(
            analysis_id=analysis_id,
            limit=None,
            offset=0,
        )
        questions = self._sidecar_questions(
            link.question_id for dataset in datasets for link in dataset.question_links
        )
        target_map = {
            EntityType.DATASET: {dataset.dataset_id for dataset in datasets},
            EntityType.ANALYSIS: {analysis.analysis_id},
        }
        exploration_nodes = self._sidecar_exploration_nodes(analysis.project_id, target_map)
        goals, goal_links = self._sidecar_goal_links(target_map)
        curation = self._sidecar_curation(
            [analysis, *datasets, *claims, *visualizations, *questions, *exploration_nodes, *goals]
        )
        return build_with_people_supervision(
            self.repository,
            lambda supervision_edges: build_analysis_provenance_document(
                base_url,
                analysis,
                datasets=datasets,
                claims=claims,
                visualizations=visualizations,
                claim_edges=claim_edges,
                supervision_edges=supervision_edges,
                questions=questions,
                exploration_nodes=exploration_nodes,
                goals=goals,
                goal_links=goal_links,
                curation=curation,
            ),
        )

    def claim_provenance(
        self,
        claim_id: UUID,
        *,
        actor: AuthContext,
        base_url: str,
    ) -> dict[str, object]:
        claim = self.api.get_claim_for_read(claim_id, actor=actor)
        visualizations, _ = self.repository.query_visualizations(
            claim_id=claim_id,
            limit=None,
            offset=0,
        )
        # Every related visualization is exported with its generating analysis,
        # including analyses that do not themselves support the claim.
        analysis_ids = list(dict.fromkeys(claim.supported_by_analysis_ids))
        for generating_analysis_id in sorted(
            {visualization.analysis_id for visualization in visualizations},
            key=str,
        ):
            if generating_analysis_id not in analysis_ids:
                analysis_ids.append(generating_analysis_id)
        analyses = [self.api.get_analysis(analysis_id) for analysis_id in analysis_ids]
        dataset_ids = set(claim.supported_by_dataset_ids)
        for analysis in analyses:
            dataset_ids.update(analysis.dataset_ids)
        datasets = [
            self.api.get_dataset(dataset_id) for dataset_id in sorted(dataset_ids)
        ]
        question_ids = set(claim.answers_question_ids)
        for dataset in datasets:
            question_ids.update(link.question_id for link in dataset.question_links)
        questions = [
            self.api.get_question(question_id) for question_id in sorted(question_ids)
        ]
        claim_edges, _ = self.repository.query_claim_edges(
            project_id=claim.project_id,
            limit=None,
            offset=0,
        )
        claim_edges = [
            edge
            for edge in claim_edges
            if edge.claim_id == claim_id or edge.target_claim_id == claim_id
        ]
        # The interpretation needs every edge endpoint's status (a rejected source
        # does not contest), so the other end of each edge is loaded explicitly.
        related_claim_ids = sorted(
            {
                other_id
                for edge in claim_edges
                for other_id in (edge.claim_id, edge.target_claim_id)
                if other_id != claim_id
            },
            key=str,
        )
        related_claims = [self.api.get_claim(related_id) for related_id in related_claim_ids]
        # The reachability closure is a superset of the committed pivots that
        # invalidate the claim (they target it), so one list feeds both the
        # effective-status interpretation and the exported exploration story.
        target_map = {
            EntityType.DATASET: {dataset.dataset_id for dataset in datasets},
            EntityType.ANALYSIS: {analysis.analysis_id for analysis in analyses},
            EntityType.CLAIM: {claim.claim_id},
        }
        exploration_nodes = self._sidecar_exploration_nodes(claim.project_id, target_map)
        goals, goal_links = self._sidecar_goal_links(target_map)
        curation = self._sidecar_curation(
            [
                claim,
                *analyses,
                *datasets,
                *questions,
                *visualizations,
                *exploration_nodes,
                *goals,
            ]
        )
        return build_with_people_supervision(
            self.repository,
            lambda supervision_edges: build_claim_provenance_document(
                base_url,
                claim,
                analyses=analyses,
                datasets=datasets,
                questions=questions,
                visualizations=visualizations,
                claim_edges=claim_edges,
                related_claims=related_claims,
                exploration_nodes=exploration_nodes,
                supervision_edges=supervision_edges,
                goals=goals,
                goal_links=goal_links,
                curation=curation,
            ),
        )

    # --- Sidecar context loaders -------------------------------------------
    #
    # Each loader reads the whole project's exploration nodes once per
    # request (limit=None); lab-scale projects hold at most a few hundred.

    def _sidecar_questions(self, question_ids: Iterable[UUID]) -> list[Question]:
        return [
            self.api.get_question(question_id)
            for question_id in sorted(set(question_ids), key=str)
        ]

    def _sidecar_exploration_nodes(
        self,
        project_id: UUID,
        target_map: dict[EntityType, set[UUID]],
    ) -> list[ExplorationNode]:
        """Exploration nodes reachable from the exported records, to a fixpoint."""

        nodes, _ = self.repository.query_exploration_nodes(
            project_id=project_id, limit=None, offset=0
        )
        known_node_ids: set[UUID] = set()
        while True:
            newly_reached = {
                node.node_id
                for node in nodes
                if node.node_id not in known_node_ids
                and exploration_node_matches_records(
                    node, target_map=target_map, known_node_ids=known_node_ids
                )
            }
            if not newly_reached:
                break
            known_node_ids |= newly_reached
        return sorted(
            (node for node in nodes if node.node_id in known_node_ids),
            key=lambda node: (node.created_at, str(node.node_id)),
        )

    def _sidecar_goal_links(
        self,
        target_map: dict[EntityType, set[UUID]],
    ) -> tuple[list[Goal], list[GoalLink]]:
        links: list[GoalLink] = []
        for entity_type, entity_ids in target_map.items():
            for entity_id in sorted(entity_ids, key=str):
                found, _ = self.repository.query_goal_links(
                    entity_type=entity_type.value, entity_id=entity_id, limit=None, offset=0
                )
                links.extend(found)
        links.sort(key=lambda link: (link.created_at, str(link.link_id)))
        goal_ids = sorted({link.goal_id for link in links}, key=str)
        return [self.api.get_goal(goal_id) for goal_id in goal_ids], links

    def _sidecar_curation(self, entities: Iterable[object]) -> CurationIndex:
        """Every accepted operation behind the records this sidecar exports."""

        change_set_ids = {
            change_set_id
            for entity in entities
            if isinstance(change_set_id := getattr(entity, "change_set_id", None), UUID)
        }
        return curation_index(
            self.api.get_graph_change_set(change_set_id)
            for change_set_id in sorted(change_set_ids, key=str)
        )

    def search(
        self,
        *,
        actor: AuthContext,
        query: str,
        project_id: UUID | None,
        goal_id: UUID | None,
        include: str | None,
        limit: int,
        offset: int,
    ) -> SearchResults:
        include_set = {
            item.strip().casefold()
            for item in (include.split(",") if include else ["questions", "notes"])
            if item.strip()
        }
        unknown_includes = include_set - _SEARCH_INCLUDE_KINDS
        if include and not include_set:
            raise ValidationError(
                f"include must name at least one of {', '.join(sorted(_SEARCH_INCLUDE_KINDS))}."
            )
        if unknown_includes:
            raise ValidationError(
                "include must be a comma-separated subset of "
                f"{', '.join(sorted(_SEARCH_INCLUDE_KINDS))}; "
                f"unknown: {', '.join(sorted(unknown_includes))}."
            )
        project_ids: set[UUID] | None
        linked_question_ids: set[UUID] | None = None
        linked_note_ids: set[UUID] | None = None
        if goal_id is not None:
            goal = self.api.get_goal(goal_id)
            goal_project_ids = self.api.require_goal_read(goal, actor=actor)
            if project_id is not None and not _goal_matches_project(
                goal,
                project_id=project_id,
                scope_project_ids=goal_project_ids,
            ):
                # Preserve the existing project mismatch behavior without
                # revealing it to callers who cannot read the full goal.
                self.api.require_project_read(project_id, actor=actor)
                raise ValidationError("goal_id must belong to project_id.")
            project_ids = {project_id} if project_id is not None else goal_project_ids
            linked_question_ids = {
                link.target.entity_id
                for link in goal.links
                if link.target.entity_type == EntityType.QUESTION
            }
            linked_note_ids = {
                link.target.entity_id
                for link in goal.links
                if link.target.entity_type == EntityType.NOTE
            }
        elif project_id is not None:
            self.api.require_project_read(project_id, actor=actor)
            project_ids = {project_id}
        else:
            project_ids = self.api.accessible_project_ids(actor)
        questions = (
            self.repository.query_questions(
                project_id=None,
                project_ids=project_ids,
                question_ids=linked_question_ids,
                search=query,
                limit=limit,
                offset=offset,
            )[0]
            if not include_set or "questions" in include_set
            else []
        )
        notes = (
            self.repository.query_notes(
                project_id=None,
                project_ids=project_ids,
                note_ids=linked_note_ids,
                search=query,
                limit=limit,
                offset=offset,
            )[0]
            if not include_set or "notes" in include_set
            else []
        )
        self.api.record_usage_event(
            verb=UsageEventVerb.SEARCH,
            resource_type=UsageEventResourceType.SEARCH,
            project_id=_single_project_id(project_ids),
            actor=actor,
            result_count=len(questions) + len(notes),
        )
        return SearchResults(questions=questions, notes=notes)

    def prepare_external_artifact_resolution(
        self,
        *,
        actor: AuthContext,
        entity_type: ExternalArtifactEntityType,
        entity_id: UUID,
        artifact_index: int,
        content_hash: str | None,
        max_bytes: int | None,
        byte_start: int | None,
        byte_end: int | None,
    ) -> PreparedExternalArtifactResolution:
        try:
            bounds = ArtifactContentBounds.for_request(
                max_bytes,
                byte_start,
                byte_end,
            )
        except ArtifactContentBoundsError as exc:
            raise ValidationError(str(exc)) from exc

        reference, project_id = self._locate_external_reference(
            actor=actor,
            entity_type=entity_type,
            entity_id=entity_id,
            artifact_index=artifact_index,
            content_hash=content_hash,
        )

        detached_reference = reference.model_copy(deep=True)
        materialized = self._materialize_reference(
            detached_reference,
            project_id,
            required_capabilities=_resolution_capabilities(bounds.byte_range),
        )
        public_target: PreparedArtifactResolutionTarget
        if type(materialized) is _PreparedRemoteStoreResolutionPlan:
            public_target = deepcopy(materialized.unavailable_result)
        else:
            public_target = deepcopy(
                cast(PreparedArtifactResolutionTarget, materialized)
            )
        authorization = object()
        prepared = PreparedExternalArtifactResolution(
            entity_type=entity_type,
            entity_id=entity_id,
            artifact_index=artifact_index,
            target=public_target,
            max_bytes=bounds.max_bytes,
            byte_range=bounds.byte_range,
            _authorization=authorization,
        )
        record = _PreparedExternalArtifactResolutionRecord(
            entity_type=entity_type,
            entity_id=entity_id,
            artifact_index=artifact_index,
            materialized=deepcopy(materialized),
            max_bytes=bounds.max_bytes,
            byte_range=bounds.byte_range,
        )
        with self._prepared_external_artifact_resolution_lock:
            self._prepared_external_artifact_resolutions[authorization] = record
        return prepared

    def resolve_prepared_external_artifact(
        self,
        prepared: PreparedExternalArtifactResolution,
    ) -> dict[str, Any]:
        """Release SQLAlchemy resources, then resolve a detached target only."""

        authorization = (
            prepared._authorization
            if type(prepared) is PreparedExternalArtifactResolution
            else None
        )
        with self._prepared_external_artifact_resolution_lock:
            record = (
                self._prepared_external_artifact_resolutions.pop(authorization, None)
                if type(authorization) is object
                else None
            )
            # The request scope itself is not a concurrent primitive. Serialize
            # repeated/forged plan cleanup while keeping external resolver work
            # outside this lock.
            self.release_read_scope()

        if record is None:
            bounds = ArtifactContentBounds.from_resolver(1, None)
            target: object = None
            entity_type: ExternalArtifactEntityType = "dataset"
            entity_id = UUID(int=0)
            artifact_index = 0
        else:
            try:
                bounds = ArtifactContentBounds.from_resolver(
                    record.max_bytes,
                    record.byte_range,
                )
            except ArtifactContentBoundsError as exc:
                raise ValidationError(str(exc)) from exc
            target = (
                self._authorize_remote_store_plan(record.materialized)
                if type(record.materialized) is _PreparedRemoteStoreResolutionPlan
                else record.materialized
            )
            entity_type = record.entity_type
            entity_id = record.entity_id
            artifact_index = record.artifact_index

        identity = snapshot_artifact_resolution_identity(target)
        if record is None or identity is None:
            result: object = None
        elif type(target) is ResolvedArtifact:
            # Static application denials never cross an injected resolver
            # boundary: a custom registry could otherwise perform cache, host,
            # network, credential, or subprocess work.
            result = target
        elif (
            type(target) is HttpStoreResolutionTarget
            or type(target) is RcloneStoreResolutionTarget
            or type(target) is GitStoreResolutionTarget
        ):
            registry = resolver_registry_for_prepared_target(
                target,
                configured=self.resolver_registry,
            )
            result = registry.resolve_prepared(
                target,
                max_bytes=bounds.max_bytes,
                byte_range=bounds.byte_range,
            )
        else:
            # Raw references and unknown targets are not prepared capabilities.
            # Fail closed before touching resolver configuration or adapters.
            result = None
        result = sanitize_artifact_resolution_result(
            result,
            identity=identity,
            bounds=bounds,
        )
        body = result.to_json_dict()
        body["entity_type"] = entity_type
        body["entity_id"] = str(entity_id)
        body["artifact_index"] = artifact_index
        body["content_base64"] = (
            base64.b64encode(result.content).decode("ascii")
            if result.is_verified and result.content is not None
            else None
        )
        return body

    def _authorize_remote_store_plan(
        self,
        plan: _PreparedRemoteStoreResolutionPlan,
    ) -> PreparedArtifactResolutionTarget:
        """Capture one post-release snapshot and mint a remote target or deny."""

        if any(
            capability not in plan.binding.capabilities
            for capability in plan.required_capabilities
        ):
            return plan.unavailable_result
        provider = self.store_authority_snapshot_provider
        if provider is None:
            return plan.unavailable_result
        proof = revalidate_store_authority_binding(provider(), plan.binding)
        if proof is None:
            return plan.unavailable_result
        target = _remote_store_resolution_target(plan, proof)
        return target if target is not None else plan.unavailable_result

    def _locate_external_reference(
        self,
        *,
        actor: AuthContext,
        entity_type: ExternalArtifactEntityType,
        entity_id: UUID,
        artifact_index: int,
        content_hash: str | None,
    ) -> tuple[ExternalArtifactReference, UUID]:
        artifacts, project_id = self._entity_artifacts(
            actor=actor,
            entity_type=entity_type,
            entity_id=entity_id,
        )
        if artifact_index >= len(artifacts):
            raise NotFoundError(
                f"No external artifact at index {artifact_index} on "
                f"{entity_type} {entity_id}."
            )
        reference = artifacts[artifact_index]
        if content_hash is not None and content_hash != reference.content_hash:
            raise ValidationError(
                "content_hash does not match the artifact at the given index."
            )
        return reference, project_id

    def _entity_artifacts(
        self,
        *,
        actor: AuthContext,
        entity_type: ExternalArtifactEntityType,
        entity_id: UUID,
    ) -> tuple[list[ExternalArtifactReference], UUID]:
        if entity_type == "analysis":
            analysis = self.api.get_analysis_for_read(entity_id, actor=actor)
            return list(analysis.external_artifacts), analysis.project_id
        if entity_type == "claim":
            claim = self.api.get_claim_for_read(entity_id, actor=actor)
            return list(claim.external_citations), claim.project_id
        dataset = self.api.get_dataset_for_read(entity_id, actor=actor)
        manifest = dataset.commit_manifest
        artifacts = list(manifest.external_artifacts) if manifest is not None else []
        return artifacts, dataset.project_id

    def _materialize_reference(
        self,
        reference: ExternalArtifactReference,
        project_id: UUID,
        *,
        required_capabilities: tuple[StoreCapability, ...],
    ) -> (
        PreparedArtifactResolutionTarget | _PreparedRemoteStoreResolutionPlan
    ):
        if reference.store_name is not None and reference.locator is not None:
            return self._resolve_store(
                reference,
                project_id,
                (reference.store_name,),
                reference.locator,
                locator_is_uri_path=False,
                required_capabilities=required_capabilities,
            )
        parsed_store = _parse_store_reference_uri(reference.uri)
        if parsed_store is None:
            if (
                reference.source_system.lower() == "store"
                or _looks_like_store_uri(reference.uri)
            ):
                return _invalid_store_reference(reference)
            # Project-authored direct references are metadata only. A project
            # role does not confer authority over the process-wide filesystem,
            # network, credential, or subprocess resolver configuration.
            return _unavailable_store_reference(reference)
        return self._resolve_store(
            reference,
            project_id,
            parsed_store.name_candidates,
            parsed_store.locator,
            locator_is_uri_path=True,
            required_capabilities=required_capabilities,
        )

    def _resolve_store(
        self,
        reference: ExternalArtifactReference,
        project_id: UUID,
        name_candidates: tuple[str, ...],
        locator: str,
        *,
        locator_is_uri_path: bool,
        required_capabilities: tuple[StoreCapability, ...],
    ) -> (
        PreparedArtifactResolutionTarget | _PreparedRemoteStoreResolutionPlan
    ):
        matches: dict[UUID, tuple[str, DataStore]] = {}
        for candidate in dict.fromkeys(name_candidates):
            candidate_store = self.repository.data_stores.get_by_name(
                project_id, candidate
            )
            if candidate_store is None or candidate_store.name != candidate:
                continue
            matches[candidate_store.store_id] = (candidate, candidate_store)
        if not matches:
            return _unavailable_store_reference(reference)
        if len(matches) != 1:
            return _invalid_store_reference(reference)
        _, store = next(iter(matches.values()))
        binding = detach_store_authority_binding(store)
        if binding is None or binding.definition.kind is StoreKind.LOCAL_FS:
            # Local I/O remains disabled until a retained grant boundary is
            # threaded into the handle-bound filesystem adapter in .63.5.
            return _unavailable_store_reference(reference)
        if any(
            capability not in binding.capabilities
            for capability in required_capabilities
        ):
            return _unavailable_store_reference(reference)

        logical_reference: ExternalArtifactReference | None = None
        parsed_locator: PortableStorePath | PinnedGitPath | None = None
        kind = binding.definition.kind
        name = binding.definition.name
        if kind is StoreKind.HTTP or is_rclone_store_kind(kind):
            portable_locator = (
                PortableStorePath.parse_uri_path(locator)
                if locator_is_uri_path
                else PortableStorePath.parse_decoded(locator)
            )
            logical_reference = _nonlocal_store_logical_reference(
                reference,
                store_name=name,
                locator=portable_locator,
                locator_is_uri_path=locator_is_uri_path,
            )
            parsed_locator = portable_locator
        elif kind is StoreKind.GIT:
            pin = (
                PinnedGitPath.parse_uri_path(locator)
                if locator_is_uri_path
                else PinnedGitPath.parse_decoded(locator)
            )
            logical_reference = _git_store_logical_reference(
                reference,
                store_name=name,
                pin=pin,
                locator_is_uri_path=locator_is_uri_path,
            )
            parsed_locator = pin
        if logical_reference is None or parsed_locator is None:
            return _invalid_store_reference(reference)
        return _PreparedRemoteStoreResolutionPlan(
            binding=binding,
            logical_reference=logical_reference,
            locator=parsed_locator,
            required_capabilities=required_capabilities,
            unavailable_result=_unavailable_store_reference(reference),
        )


def _goal_matches_project(
    goal: Goal,
    *,
    project_id: UUID,
    scope_project_ids: set[UUID],
) -> bool:
    if goal.project_id is not None:
        return goal.project_id == project_id
    return project_id in scope_project_ids


def _single_project_id(project_ids: set[UUID] | None) -> UUID | None:
    if project_ids is None or len(project_ids) != 1:
        return None
    return next(iter(project_ids))


@dataclass(frozen=True, slots=True)
class _ParsedStoreReferenceUri:
    name_candidates: tuple[str, ...]
    locator: str


def _resolution_capabilities(
    byte_range: tuple[int, int] | None,
) -> tuple[StoreCapability, ...]:
    required = [StoreCapability.BYTES_BY_PATH]
    if byte_range is not None:
        required.append(StoreCapability.BYTE_RANGE)
    return tuple(required)


def _remote_store_resolution_target(
    plan: _PreparedRemoteStoreResolutionPlan,
    proof: StoreAuthorityUseProof,
) -> (
    HttpStoreResolutionTarget
    | RcloneStoreResolutionTarget
    | GitStoreResolutionTarget
    | None
):
    kind = proof.definition.kind
    if kind is StoreKind.HTTP and type(plan.locator) is PortableStorePath:
        return http_store_resolution_target(
            proof,
            locator=plan.locator,
            logical_reference=plan.logical_reference,
        )
    if is_rclone_store_kind(kind) and type(plan.locator) is PortableStorePath:
        return rclone_store_resolution_target(
            proof,
            locator=plan.locator,
            logical_reference=plan.logical_reference,
        )
    if kind is StoreKind.GIT and type(plan.locator) is PinnedGitPath:
        return git_store_resolution_target(
            proof,
            pin=plan.locator,
            logical_reference=plan.logical_reference,
        )
    return None


def _nonlocal_store_logical_reference(
    reference: ExternalArtifactReference,
    *,
    store_name: str,
    locator: PortableStorePath | None,
    locator_is_uri_path: bool,
) -> ExternalArtifactReference | None:
    """Canonicalize one validated nonlocal ``store://`` identity."""

    canonical_uri = (
        canonical_store_uri(store_name, locator) if locator is not None else None
    )
    if canonical_uri is None or locator is None:
        return None
    accepted_uris = {
        canonical_uri,
        f"store://{store_name}/{locator.uri_path}",
    }
    if not locator_is_uri_path:
        accepted_uris.add(f"store://{store_name}/{locator.path}")
    if reference.uri not in accepted_uris:
        return None
    return reference.model_copy(
        update={
            "source_system": "store",
            "uri": canonical_uri,
            "store_name": store_name,
            "locator": locator.path,
        },
        deep=True,
    )


def _git_store_logical_reference(
    reference: ExternalArtifactReference,
    *,
    store_name: str,
    pin: PinnedGitPath | None,
    locator_is_uri_path: bool,
) -> ExternalArtifactReference | None:
    """Canonicalize one validated immutable registered-Git identity."""

    canonical_uri = (
        canonical_git_store_uri(store_name, pin) if pin is not None else None
    )
    if canonical_uri is None or pin is None:
        return None
    accepted_uris = {
        canonical_uri,
        f"store://{store_name}/{pin.uri_path}",
    }
    if not locator_is_uri_path:
        accepted_uris.add(f"store://{store_name}/{pin.locator}")
    if reference.uri not in accepted_uris:
        return None
    return reference.model_copy(
        update={
            "source_system": "store",
            "uri": canonical_uri,
            "store_name": store_name,
            "locator": pin.locator,
        },
        deep=True,
    )


def _parse_store_reference_uri(uri: str) -> _ParsedStoreReferenceUri | None:
    """Retain legacy non-local URI parsing until kind-specific hardening lands."""

    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme.lower() != "store" or not parsed.netloc:
        return None
    canonical_name = parse_canonical_store_authority(parsed.netloc)
    name_candidates = tuple(
        dict.fromkeys(
            candidate
            for candidate in (
                canonical_name,
                parsed.netloc if is_valid_store_name(parsed.netloc) else None,
            )
            if candidate is not None
        )
    )
    if not name_candidates:
        return None
    return _ParsedStoreReferenceUri(
        name_candidates=name_candidates,
        locator=parsed.path.lstrip("/"),
    )


def _looks_like_store_uri(uri: str) -> bool:
    """Classify malformed store-shaped input without reflecting its contents."""

    return isinstance(uri, str) and uri.lstrip().lower().startswith("store:")


def _safe_store_reference(reference: ExternalArtifactReference) -> ExternalArtifactReference:
    """Keep store failures static without reflecting a locator or registered root."""

    return ExternalArtifactReference(
        kind=reference.kind,
        source_system="store",
        uri="store://[redacted]",
        content_hash=reference.content_hash,
    )


def _invalid_store_reference(reference: ExternalArtifactReference) -> ResolvedArtifact:
    return unresolved(
        _safe_store_reference(reference),
        detail="Store artifact reference is invalid.",
    )


def _unavailable_store_reference(reference: ExternalArtifactReference) -> ResolvedArtifact:
    return unresolved(
        _safe_store_reference(reference),
        detail="Store artifact could not be resolved.",
    )
