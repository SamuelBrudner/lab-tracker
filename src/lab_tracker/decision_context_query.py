"""Repository-backed readers for assistant decision-context assembly."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal, Protocol, TypeVar
from uuid import UUID

from lab_tracker.claim_effective_status import ClaimStatementHistory, load_claim_interpretations
from lab_tracker.decision_context_types import JsonObject
from lab_tracker.models import (
    Analysis,
    Claim,
    ClaimEdge,
    Dataset,
    ExplorationNode,
    Note,
    Project,
    ProjectCoverageSummary,
    Question,
    Session,
    Visualization,
)

EntityT_co = TypeVar("EntityT_co", covariant=True)


class DecisionContextEntityReader(Protocol[EntityT_co]):
    """Read one entity for decision-context anchor resolution."""

    def get(self, entity_id: UUID) -> EntityT_co | None: ...


class DecisionContextJsonModel(Protocol):
    """Pydantic-shaped value serialized into a decision-context envelope."""

    def model_dump(self, *, mode: Literal["json"]) -> dict[str, Any]: ...


class DecisionContextProjectModel(DecisionContextJsonModel, Protocol):
    project_id: UUID


class DecisionContextRepository(Protocol):
    """Persistence capabilities consumed by ``RepositoryDecisionContextReader``."""

    @property
    def projects(self) -> DecisionContextEntityReader[Project]: ...

    @property
    def questions(self) -> DecisionContextEntityReader[Question]: ...

    @property
    def datasets(self) -> DecisionContextEntityReader[Dataset]: ...

    @property
    def analyses(self) -> DecisionContextEntityReader[Analysis]: ...

    @property
    def claims(self) -> DecisionContextEntityReader[Claim]: ...

    @property
    def entity_versions(self) -> ClaimStatementHistory: ...

    @property
    def visualizations(self) -> DecisionContextEntityReader[Visualization]: ...

    def query_projects(
        self,
        *,
        group_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        created_by: str | None = None,
        client_capture_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[Project], int]: ...

    def query_questions(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        question_ids: set[UUID] | None = None,
        status: str | None = None,
        question_type: str | None = None,
        search: str | None = None,
        created_by: str | None = None,
        client_capture_id: str | None = None,
        parent_question_id: UUID | None = None,
        ancestor_question_id: UUID | None = None,
        superseded_by_question_ids: set[UUID] | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
        updated_first: bool = False,
    ) -> tuple[list[Question], int]: ...

    def query_notes(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        note_ids: set[UUID] | None = None,
        status: str | None = None,
        search: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        client_capture_id: str | None = None,
        target_entity_type: str | None = None,
        target_entity_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Note], int]: ...

    def project_ids_with_search_matches(
        self,
        *,
        search: str,
        project_ids: set[UUID] | None = None,
        limit: int | None = None,
    ) -> set[UUID]: ...

    def query_sessions(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        session_type: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Session], int]: ...

    def query_datasets(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Dataset], int]: ...

    def query_analyses(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        dataset_id: UUID | None = None,
        question_id: UUID | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Analysis], int]: ...

    def query_claims(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        status: str | None = None,
        dataset_id: UUID | None = None,
        analysis_id: UUID | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Claim], int]: ...

    def query_claim_edges(
        self,
        *,
        project_id: UUID | None = None,
        claim_id: UUID | None = None,
        target_claim_id: UUID | None = None,
        relation: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[list[ClaimEdge], int]: ...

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

    def project_coverage_summary(self, project_id: UUID) -> ProjectCoverageSummary: ...

    def query_visualizations(
        self,
        *,
        project_id: UUID | None = None,
        project_ids: set[UUID] | None = None,
        analysis_id: UUID | None = None,
        claim_id: UUID | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
        recent_first: bool = False,
    ) -> tuple[list[Visualization], int]: ...


class RepositoryDecisionContextReader:
    """Decision-context reader backed by a request-scoped repository."""

    def __init__(
        self,
        repository: DecisionContextRepository,
        *,
        accessible_project_ids: set[UUID] | None = None,
    ) -> None:
        self._repository = repository
        self._accessible_project_ids = accessible_project_ids

    def _project_allowed(self, project_id: str | None) -> bool:
        if self._accessible_project_ids is None:
            return True
        if project_id is None:
            return False
        try:
            return UUID(str(project_id)) in self._accessible_project_ids
        except ValueError:
            return False

    def _project_filter(self, project_id: str | None) -> set[UUID] | None:
        if project_id is not None:
            return None
        return self._accessible_project_ids

    def list_projects(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JsonObject:
        items, total = self._repository.query_projects(
            project_ids=self._accessible_project_ids,
            status=status,
            limit=limit,
            offset=offset,
        )
        return _list_payload(items, total, limit, offset)

    def get_project(self, project_id: str) -> JsonObject | None:
        if not self._project_allowed(project_id):
            return None
        project = self._repository.projects.get(UUID(str(project_id)))
        return _entity_to_json(project) if project is not None else None

    def get_question(self, question_id: str) -> JsonObject | None:
        question = self._repository.questions.get(UUID(str(question_id)))
        return self._project_entity_to_json(question)

    def get_dataset(self, dataset_id: str) -> JsonObject | None:
        dataset = self._repository.datasets.get(UUID(str(dataset_id)))
        return self._project_entity_to_json(dataset)

    def get_analysis(self, analysis_id: str) -> JsonObject | None:
        analysis = self._repository.analyses.get(UUID(str(analysis_id)))
        return self._project_entity_to_json(analysis)

    def get_claim(self, claim_id: str) -> JsonObject | None:
        claim = self._repository.claims.get(UUID(str(claim_id)))
        if claim is None or not self._project_allowed(str(claim.project_id)):
            return None
        [payload] = self._claims_to_json([claim])
        return payload

    def _claims_to_json(self, claims: list[Claim]) -> list[JsonObject]:
        """Claim JSON plus the read-time interpretation the assistant must not ignore."""

        interpretations = load_claim_interpretations(self._repository, claims)
        payloads: list[JsonObject] = []
        for claim in claims:
            interpretation = interpretations[claim.claim_id]
            payload = _entity_to_json(claim)
            payload.update(
                {
                    "effective_status": interpretation.effective_status.value,
                    "superseded_by_claim_id": _optional_id(
                        interpretation.superseded_by_claim_id
                    ),
                    "contested_by_claim_ids": [
                        str(item) for item in interpretation.contested_by_claim_ids
                    ],
                    "invalidated_by_node_id": _optional_id(interpretation.invalidated_by_node_id),
                    "pre_registered": interpretation.pre_registered,
                }
            )
            payloads.append(payload)
        return payloads

    def get_visualization(self, visualization_id: str) -> JsonObject | None:
        visualization = self._repository.visualizations.get(UUID(str(visualization_id)))
        if visualization is None:
            return None
        analysis = self._repository.analyses.get(visualization.analysis_id)
        if analysis is None or not self._project_allowed(str(analysis.project_id)):
            return None
        return _entity_to_json(visualization)

    def _project_entity_to_json(
        self,
        entity: DecisionContextProjectModel | None,
    ) -> JsonObject | None:
        if entity is None:
            return None
        project_id = getattr(entity, "project_id", None)
        if not self._project_allowed(str(project_id)):
            return None
        return _entity_to_json(entity)

    def list_questions(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        question_type: str | None = None,
        search: str | None = None,
        created_by: str | None = None,
        parent_question_id: str | None = None,
        ancestor_question_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
        updated_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_questions(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            status=status,
            question_type=question_type,
            search=search,
            created_by=created_by,
            parent_question_id=_uuid_or_none(parent_question_id),
            ancestor_question_id=_uuid_or_none(ancestor_question_id),
            limit=limit,
            offset=offset,
            recent_first=recent_first,
            updated_first=updated_first,
        )
        return _list_payload(items, total, limit, offset)

    def list_notes(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        target_entity_type: str | None = None,
        target_entity_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_notes(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            status=status,
            created_by=created_by,
            since=since,
            until=until,
            target_entity_type=target_entity_type,
            target_entity_id=_uuid_or_none(target_entity_id),
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return _list_payload(items, total, limit, offset)

    def search(
        self,
        query: str,
        *,
        project_id: str | None = None,
        include: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> JsonObject:
        include_set = {
            item.strip().casefold()
            for item in (include.split(",") if include else ["questions", "notes"])
            if item.strip()
        }
        if project_id is not None and not self._project_allowed(project_id):
            return {
                "data": {"questions": [], "notes": []},
                "meta": {"questions_count": 0, "notes_count": 0},
            }
        project_ids = (
            {UUID(str(project_id))}
            if project_id is not None
            else self._accessible_project_ids
        )
        if not include_set or "questions" in include_set:
            questions, questions_total = self._repository.query_questions(
                project_id=None,
                project_ids=project_ids,
                search=query,
                limit=limit,
                offset=offset,
                recent_first=True,
            )
        else:
            questions, questions_total = [], 0
        if not include_set or "notes" in include_set:
            notes, notes_total = self._repository.query_notes(
                project_id=None,
                project_ids=project_ids,
                search=query,
                limit=limit,
                offset=offset,
                recent_first=True,
            )
        else:
            notes, notes_total = [], 0
        return {
            "data": {
                "questions": [_entity_to_json(item) for item in questions],
                "notes": [_entity_to_json(item) for item in notes],
            },
            "meta": {"questions_count": questions_total, "notes_count": notes_total},
        }

    def project_ids_with_search_matches(self, query: str, *, limit: int = 50) -> set[str]:
        project_ids = self._repository.project_ids_with_search_matches(
            search=query,
            project_ids=self._accessible_project_ids,
            limit=limit,
        )
        return {str(project_id) for project_id in project_ids}

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        session_type: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_sessions(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            status=status,
            session_type=session_type,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return _list_payload(items, total, limit, offset)

    def list_datasets(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_datasets(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            status=status,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return _list_payload(items, total, limit, offset)

    def list_analyses(
        self,
        *,
        project_id: str | None = None,
        dataset_id: str | None = None,
        question_id: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_analyses(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            dataset_id=_uuid_or_none(dataset_id),
            question_id=_uuid_or_none(question_id),
            status=status,
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return _list_payload(items, total, limit, offset)

    def list_claims(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        dataset_id: str | None = None,
        analysis_id: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_claims(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            status=status,
            dataset_id=_uuid_or_none(dataset_id),
            analysis_id=_uuid_or_none(analysis_id),
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return {
            "data": self._claims_to_json(items),
            "meta": {"limit": limit, "offset": offset, "total": total},
        }

    def list_visualizations(
        self,
        *,
        project_id: str | None = None,
        analysis_id: str | None = None,
        claim_id: str | None = None,
        created_by: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_visualizations(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            analysis_id=_uuid_or_none(analysis_id),
            claim_id=_uuid_or_none(claim_id),
            created_by=created_by,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return _list_payload(items, total, limit, offset)

    def list_exploration_nodes(
        self,
        *,
        project_id: str | None = None,
        node_type: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        limit: int = 50,
        offset: int = 0,
        recent_first: bool = False,
    ) -> JsonObject:
        if project_id is not None and not self._project_allowed(project_id):
            return _list_payload([], 0, limit, offset)
        items, total = self._repository.query_exploration_nodes(
            project_id=_uuid_or_none(project_id),
            project_ids=self._project_filter(project_id),
            node_type=node_type,
            status=status,
            created_by=created_by,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return _list_payload(items, total, limit, offset)

    def project_coverage(self, project_id: str) -> JsonObject | None:
        if not self._project_allowed(project_id):
            return None
        summary = self._repository.project_coverage_summary(UUID(str(project_id)))
        return _entity_to_json(summary)


def _uuid_or_none(value: str | None) -> UUID | None:
    if value is None:
        return None
    return UUID(str(value))


def _optional_id(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _entity_to_json(entity: DecisionContextJsonModel) -> JsonObject:
    return entity.model_dump(mode="json")


def _list_payload(
    items: Iterable[DecisionContextJsonModel],
    total: int,
    limit: int,
    offset: int,
) -> JsonObject:
    return {
        "data": [_entity_to_json(item) for item in items],
        "meta": {"limit": limit, "offset": offset, "total": total},
    }
