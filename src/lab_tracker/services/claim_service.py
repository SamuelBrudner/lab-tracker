"""Claim domain service."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from lab_tracker.auth import AuthContext
from lab_tracker.claim_effective_status import load_claim_interpretations
from lab_tracker.errors import NotFoundError, OpaqueTargetNotFoundError, ValidationError
from lab_tracker.models import (
    Claim,
    ClaimEdge,
    ClaimRelation,
    ClaimStatus,
    EntityOrigin,
    EntityType,
    ExternalArtifactReference,
    external_artifact_uri_validation_error,
    utc_now,
)
from lab_tracker.patching import NOT_PROVIDED, PatchValue, is_provided
from lab_tracker.reference_registry import DeletableEntity
from lab_tracker.schemas import ClaimRead
from lab_tracker.services.base import BaseService, ServiceContext
from lab_tracker.services.dataset_service import DatasetService
from lab_tracker.services.deletion_references import prepare_entity_deletion
from lab_tracker.services.project_authorization import ProjectAuthorizationPolicy
from lab_tracker.services.project_service import ProjectService
from lab_tracker.services.question_service import QuestionService
from lab_tracker.services.shared import (
    _ensure_claim_confidence,
    _ensure_claim_status_transition,
    _ensure_claim_support_links,
    actor_user_fk,
    actor_user_id,
    ensure_non_empty,
    terminal_reason_for_patch,
    terminal_reason_for_status,
    unique_ids,
)

if TYPE_CHECKING:
    from lab_tracker.repository import LabTrackerRepository
    from lab_tracker.services.analysis_service import AnalysisService
    from lab_tracker.services.entity_version_service import EntityVersionService


class ClaimService(BaseService):
    def __init__(
        self,
        context: ServiceContext,
        *,
        projects: ProjectService,
        datasets: DatasetService,
        questions: QuestionService,
        analyses_provider: Callable[[], AnalysisService],
        versions: EntityVersionService,
        authorization: ProjectAuthorizationPolicy,
    ) -> None:
        super().__init__(context)
        self.projects = projects
        self.datasets = datasets
        self.questions = questions
        self._analyses_provider = analyses_provider
        self.versions = versions
        self.authorization = authorization

    @property
    def analyses(self) -> AnalysisService:
        return self._analyses_provider()

    def create_claim(
        self,
        project_id: UUID,
        statement: str,
        confidence: float,
        *,
        status: ClaimStatus = ClaimStatus.PROPOSED,
        terminal_reason: str | None = None,
        falsification_criteria: str | None = None,
        verification_plan: str | None = None,
        refuting_outcome: str | None = None,
        supported_by_dataset_ids: Iterable[UUID] | None = None,
        supported_by_analysis_ids: Iterable[UUID] | None = None,
        answers_question_ids: Iterable[UUID] | None = None,
        external_citations: Iterable[ExternalArtifactReference] | None = None,
        actor: AuthContext | None = None,
        origin: EntityOrigin = EntityOrigin.USER,
        change_set_id: UUID | None = None,
        origin_provider: str | None = None,
        origin_model: str | None = None,
        origin_prompt_version: str | None = None,
    ) -> Claim:
        self.authorization.require_contributor(project_id, actor=actor)
        self.projects.get_project(project_id)
        ensure_non_empty(statement, "statement")
        _ensure_claim_confidence(confidence)
        with self.application_transaction():
            # Dataset/analysis delete guards read claim support links under
            # this project lock, so validation and insert cannot interleave.
            self.repository.lock_project_references(project_id)
            dataset_ids, analysis_ids = self._resolve_claim_support_links(
                project_id,
                supported_by_dataset_ids,
                supported_by_analysis_ids,
            )
            question_ids = self._resolve_claim_question_links(project_id, answers_question_ids)
            citations = _normalize_external_citations(external_citations)
            _ensure_claim_support_links(status, dataset_ids, analysis_ids)
            resolved_terminal_reason = terminal_reason_for_status(
                None,
                status,
                ClaimStatus.REJECTED,
                terminal_reason,
                entity_name="Claim",
            )
            claim = Claim(
                claim_id=uuid4(),
                project_id=project_id,
                statement=statement.strip(),
                confidence=confidence,
                status=status,
                terminal_reason=resolved_terminal_reason,
                falsification_criteria=_normalize_optional_text(falsification_criteria),
                verification_plan=_normalize_optional_text(verification_plan),
                refuting_outcome=_normalize_optional_text(refuting_outcome),
                supported_by_dataset_ids=dataset_ids,
                supported_by_analysis_ids=analysis_ids,
                answers_question_ids=question_ids,
                external_citations=citations,
                created_by=actor_user_id(actor),
                created_by_user_id=actor_user_fk(actor, self.repository),
                origin=origin,
                change_set_id=change_set_id,
                origin_provider=origin_provider,
                origin_model=origin_model,
                origin_prompt_version=origin_prompt_version,
            )
            with self.unit_of_work() as repository:
                self._save_claim(repository, claim, actor=actor, change_set_id=change_set_id)
        return claim

    def get_claim(self, claim_id: UUID) -> Claim:
        return self.get_from_repository(
            entity_id=claim_id,
            label="Claim",
            loader=lambda repository: repository.claims.get(claim_id),
        )

    def get_claim_for_read(
        self,
        claim_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> Claim:
        try:
            claim = self.get_claim(claim_id)
        except NotFoundError as exc:
            raise OpaqueTargetNotFoundError("Claim does not exist.") from exc
        if not self.authorization.can_read(claim.project_id, actor=actor):
            raise OpaqueTargetNotFoundError("Claim does not exist.")
        return claim

    def list_claims(
        self,
        *,
        project_id: UUID | None = None,
        status: ClaimStatus | None = None,
        dataset_id: UUID | None = None,
        analysis_id: UUID | None = None,
    ) -> list[Claim]:
        return self.query_from_repository(
            loader=lambda repository: repository.query_claims(
                project_id=project_id,
                status=status.value if status is not None else None,
                dataset_id=dataset_id,
                analysis_id=analysis_id,
                limit=None,
                offset=0,
            ),
        )

    def interpret_claims(self, claims: Sequence[Claim]) -> list[ClaimRead]:
        """Attach the read-time interpretation to each claim, preserving input order."""

        interpretations = load_claim_interpretations(self.repository, claims)
        return [ClaimRead.from_claim(claim, interpretations[claim.claim_id]) for claim in claims]

    def update_claim(
        self,
        claim_id: UUID,
        *,
        statement: PatchValue[str | None] = NOT_PROVIDED,
        confidence: PatchValue[float | None] = NOT_PROVIDED,
        status: PatchValue[ClaimStatus | None] = NOT_PROVIDED,
        terminal_reason: PatchValue[str | None] = NOT_PROVIDED,
        falsification_criteria: PatchValue[str | None] = NOT_PROVIDED,
        verification_plan: PatchValue[str | None] = NOT_PROVIDED,
        refuting_outcome: PatchValue[str | None] = NOT_PROVIDED,
        supported_by_dataset_ids: PatchValue[Iterable[UUID] | None] = NOT_PROVIDED,
        supported_by_analysis_ids: PatchValue[Iterable[UUID] | None] = NOT_PROVIDED,
        answers_question_ids: PatchValue[Iterable[UUID] | None] = NOT_PROVIDED,
        external_citations: PatchValue[
            Iterable[ExternalArtifactReference] | None
        ] = NOT_PROVIDED,
        actor: AuthContext | None = None,
        origin: EntityOrigin | None = None,
        change_set_id: UUID | None = None,
        origin_provider: str | None = None,
        origin_model: str | None = None,
        origin_prompt_version: str | None = None,
    ) -> Claim:
        claim = self.get_claim(claim_id)
        self.authorization.require_contributor(claim.project_id, actor=actor)
        with self.application_transaction():
            # Support links and status gate analysis/dataset deletion; change
            # them under the same project lock those delete guards hold.
            self.repository.lock_project_references(claim.project_id)
            return self._update_claim_locked(
                claim_id,
                statement=statement,
                confidence=confidence,
                status=status,
                terminal_reason=terminal_reason,
                falsification_criteria=falsification_criteria,
                verification_plan=verification_plan,
                refuting_outcome=refuting_outcome,
                supported_by_dataset_ids=supported_by_dataset_ids,
                supported_by_analysis_ids=supported_by_analysis_ids,
                answers_question_ids=answers_question_ids,
                external_citations=external_citations,
                actor=actor,
                origin=origin,
                change_set_id=change_set_id,
                origin_provider=origin_provider,
                origin_model=origin_model,
                origin_prompt_version=origin_prompt_version,
            )

    def _update_claim_locked(
        self,
        claim_id: UUID,
        *,
        statement: PatchValue[str | None] = NOT_PROVIDED,
        confidence: PatchValue[float | None] = NOT_PROVIDED,
        status: PatchValue[ClaimStatus | None] = NOT_PROVIDED,
        terminal_reason: PatchValue[str | None] = NOT_PROVIDED,
        falsification_criteria: PatchValue[str | None] = NOT_PROVIDED,
        verification_plan: PatchValue[str | None] = NOT_PROVIDED,
        refuting_outcome: PatchValue[str | None] = NOT_PROVIDED,
        supported_by_dataset_ids: PatchValue[Iterable[UUID] | None] = NOT_PROVIDED,
        supported_by_analysis_ids: PatchValue[Iterable[UUID] | None] = NOT_PROVIDED,
        answers_question_ids: PatchValue[Iterable[UUID] | None] = NOT_PROVIDED,
        external_citations: PatchValue[
            Iterable[ExternalArtifactReference] | None
        ] = NOT_PROVIDED,
        actor: AuthContext | None = None,
        origin: EntityOrigin | None = None,
        change_set_id: UUID | None = None,
        origin_provider: str | None = None,
        origin_model: str | None = None,
        origin_prompt_version: str | None = None,
    ) -> Claim:
        claim = self.get_claim(claim_id)
        self.authorization.require_contributor(claim.project_id, actor=actor)
        before = claim.model_copy(deep=True)
        if is_provided(status):
            if status is None:
                raise ValidationError("status must not be null.")
            next_status = status
        else:
            next_status = claim.status
        for field_name, value in (
            ("statement", statement),
            ("confidence", confidence),
            ("supported_by_dataset_ids", supported_by_dataset_ids),
            ("supported_by_analysis_ids", supported_by_analysis_ids),
            ("answers_question_ids", answers_question_ids),
            ("external_citations", external_citations),
        ):
            if is_provided(value) and value is None:
                raise ValidationError(f"{field_name} must not be null.")
        _ensure_claim_status_transition(claim.status, next_status)
        resolved_terminal_reason = terminal_reason_for_patch(
            claim.status,
            next_status,
            ClaimStatus.REJECTED,
            terminal_reason,
            entity_name="Claim",
        )
        support_links_provided = is_provided(supported_by_dataset_ids) or is_provided(
            supported_by_analysis_ids
        )
        if claim.status != ClaimStatus.PROPOSED and (
            is_provided(statement)
            or is_provided(confidence)
            or is_provided(answers_question_ids)
            or is_provided(external_citations)
            or is_provided(falsification_criteria)
            or is_provided(verification_plan)
            or is_provided(refuting_outcome)
        ):
            raise ValidationError("Only proposed claims can be edited.")
        if support_links_provided and not _support_links_editable(claim.status, next_status):
            raise ValidationError("Only proposed claims can be edited.")
        normalized_statement: str | None = None
        if is_provided(statement):
            ensure_non_empty(statement, "statement")
            normalized_statement = statement.strip()
        if is_provided(confidence):
            _ensure_claim_confidence(confidence)
        support_links_changed = (
            is_provided(supported_by_dataset_ids)
            or is_provided(supported_by_analysis_ids)
        )
        next_dataset_ids = claim.supported_by_dataset_ids
        next_analysis_ids = claim.supported_by_analysis_ids
        if support_links_changed:
            next_dataset_ids, next_analysis_ids = self._resolve_claim_support_links(
                claim.project_id,
                claim.supported_by_dataset_ids
                if not is_provided(supported_by_dataset_ids)
                else supported_by_dataset_ids,
                claim.supported_by_analysis_ids
                if not is_provided(supported_by_analysis_ids)
                else supported_by_analysis_ids,
            )
        next_question_ids: list[UUID] | None = None
        if is_provided(answers_question_ids):
            next_question_ids = self._resolve_claim_question_links(
                claim.project_id, answers_question_ids
            )
        normalized_citations: list[ExternalArtifactReference] | None = None
        if is_provided(external_citations):
            normalized_citations = _normalize_external_citations(external_citations)
        normalized_falsification_criteria: str | None = None
        if is_provided(falsification_criteria):
            normalized_falsification_criteria = (
                _normalize_optional_text(falsification_criteria)
                if falsification_criteria is not None
                else None
            )
        normalized_verification_plan: str | None = None
        if is_provided(verification_plan):
            normalized_verification_plan = (
                _normalize_optional_text(verification_plan)
                if verification_plan is not None
                else None
            )
        normalized_refuting_outcome: str | None = None
        if is_provided(refuting_outcome):
            normalized_refuting_outcome = (
                _normalize_optional_text(refuting_outcome)
                if refuting_outcome is not None
                else None
            )
        _ensure_claim_support_links(
            next_status,
            next_dataset_ids,
            next_analysis_ids,
        )

        if is_provided(statement):
            claim.statement = normalized_statement
        if is_provided(confidence):
            claim.confidence = confidence
        if support_links_changed:
            claim.supported_by_dataset_ids = next_dataset_ids
            claim.supported_by_analysis_ids = next_analysis_ids
        if next_question_ids is not None:
            claim.answers_question_ids = next_question_ids
        if normalized_citations is not None:
            claim.external_citations = normalized_citations
        if is_provided(falsification_criteria):
            claim.falsification_criteria = normalized_falsification_criteria
        if is_provided(verification_plan):
            claim.verification_plan = normalized_verification_plan
        if is_provided(refuting_outcome):
            claim.refuting_outcome = normalized_refuting_outcome
        if is_provided(status):
            claim.status = status
        if is_provided(resolved_terminal_reason):
            claim.terminal_reason = resolved_terminal_reason
        if origin is not None:
            claim.origin = origin
        if change_set_id is not None:
            claim.change_set_id = change_set_id
        if origin_provider is not None:
            claim.origin_provider = origin_provider
        if origin_model is not None:
            claim.origin_model = origin_model
        if origin_prompt_version is not None:
            claim.origin_prompt_version = origin_prompt_version
        if claim == before:
            return claim
        claim.updated_at = utc_now()
        with self.unit_of_work() as repository:
            self._save_claim(repository, claim, actor=actor, change_set_id=change_set_id)
        return claim

    def _save_claim(
        self,
        repository: LabTrackerRepository,
        claim: Claim,
        *,
        actor: AuthContext | None,
        change_set_id: UUID | None = None,
    ) -> None:
        repository.claims.save(claim)
        self.versions.record_entity_version(
            repository,
            entity_type=EntityType.CLAIM,
            entity_id=claim.claim_id,
            entity=claim,
            change_set_id=change_set_id,
            actor=actor,
        )

    def detach_deleted_analysis(
        self, repository: LabTrackerRepository, analysis_id: UUID, *, actor: AuthContext | None
    ) -> None:
        """Check and version support changes under the analysis deletion's project lock."""
        claims, _ = repository.query_claims(analysis_id=analysis_id)
        for claim in claims:
            claim.supported_by_analysis_ids.remove(analysis_id)
            if (
                claim.status not in {ClaimStatus.PROPOSED, ClaimStatus.REJECTED}
                and not claim.supported_by_dataset_ids
                and not claim.supported_by_analysis_ids
            ):
                raise ValidationError(
                    "Analysis cannot be deleted while it is the last support link "
                    "for a non-proposed claim."
                )
        for claim in claims:
            claim.updated_at = utc_now()
            self._save_claim(repository, claim, actor=actor)

    def delete_claim(self, claim_id: UUID, *, actor: AuthContext | None = None) -> Claim:
        located_claim = self.get_claim(claim_id)
        self.authorization.require_contributor(located_claim.project_id, actor=actor)
        with self.application_transaction(), self.unit_of_work() as repository:
            repository.lock_project_references(located_claim.project_id)
            claim = self.get_claim(claim_id)
            self.authorization.require_contributor(claim.project_id, actor=actor)
            if claim.status != ClaimStatus.PROPOSED:
                raise ValidationError(
                    "Only proposed claims can be deleted; reject a claim with a "
                    "terminal_reason to retire it."
                )
            prepare_entity_deletion(
                repository,
                DeletableEntity.CLAIM,
                claim_id,
                project_id=claim.project_id,
            )
            repository.claims.delete(claim_id)
        return claim

    def create_claim_edge(
        self,
        claim_id: UUID,
        *,
        target_claim_id: UUID,
        relation: ClaimRelation,
        actor: AuthContext | None = None,
    ) -> ClaimEdge:
        located_claim = self.get_claim(claim_id)
        self.authorization.require_contributor(located_claim.project_id, actor=actor)
        with self.application_transaction(), self.unit_of_work() as repository:
            # Serialize the read-validate-insert cycle check per project: two
            # concurrent A->B and B->A creates must not both see an acyclic
            # graph. Everything below re-reads after the lock.
            repository.lock_project_references(located_claim.project_id)
            claim = self.get_claim(claim_id)
            target_claim = self.get_claim(target_claim_id)
            self.authorization.require_contributor(claim.project_id, actor=actor)
            if claim.project_id != target_claim.project_id:
                raise ValidationError("Claim edges must link claims in the same project.")
            if claim.claim_id == target_claim.claim_id:
                raise ValidationError("Claim edges cannot target the source claim.")
            existing_edges = self.list_claim_edges(project_id=claim.project_id)
            if any(
                edge.claim_id == claim.claim_id
                and edge.target_claim_id == target_claim.claim_id
                and edge.relation == relation
                for edge in existing_edges
            ):
                raise ValidationError("Duplicate claim edge.")
            _ensure_claim_edge_would_not_cycle(
                existing_edges,
                claim_id=claim.claim_id,
                target_claim_id=target_claim.claim_id,
            )
            edge = ClaimEdge(
                edge_id=uuid4(),
                claim_id=claim.claim_id,
                target_claim_id=target_claim.claim_id,
                relation=relation,
                created_by=actor_user_id(actor),
                created_by_user_id=actor_user_fk(actor, repository),
            )
            repository.claim_edges.save(edge)
        return edge

    def delete_claim_edge(
        self,
        claim_id: UUID,
        edge_id: UUID,
        *,
        actor: AuthContext | None = None,
    ) -> ClaimEdge:
        """Remove a mis-asserted relation; the correction path for derived status.

        Edges carry no status of their own, so there is no state guard: deleting
        the edge simply stops it counting toward the target's effective status.
        An edge that exists under another source claim is reported as absent so
        the URL does not leak which claim it belongs to.
        """

        edge = self._get_claim_edge_for_source(claim_id, edge_id)
        claim = self.get_claim(edge.claim_id)
        self.authorization.require_contributor(claim.project_id, actor=actor)
        with self.application_transaction(), self.unit_of_work() as repository:
            repository.lock_project_references(claim.project_id)
            edge = self._get_claim_edge_for_source(claim_id, edge_id)
            repository.claim_edges.delete(edge.edge_id)
        return edge

    def _get_claim_edge_for_source(self, claim_id: UUID, edge_id: UUID) -> ClaimEdge:
        edge = self.get_from_repository(
            entity_id=edge_id,
            label="Claim edge",
            loader=lambda repository: repository.claim_edges.get(edge_id),
        )
        if edge.claim_id != claim_id:
            raise OpaqueTargetNotFoundError("Claim edge does not exist.")
        return edge

    def list_claim_edges(
        self,
        *,
        project_id: UUID | None = None,
        claim_id: UUID | None = None,
        target_claim_id: UUID | None = None,
        relation: ClaimRelation | None = None,
    ) -> list[ClaimEdge]:
        if project_id is not None:
            self.projects.get_project(project_id)
        return self.query_from_repository(
            loader=lambda repository: repository.query_claim_edges(
                project_id=project_id,
                claim_id=claim_id,
                target_claim_id=target_claim_id,
                relation=relation.value if relation is not None else None,
                limit=None,
                offset=0,
            ),
        )

    def _resolve_claim_support_links(
        self,
        project_id: UUID,
        dataset_ids: Iterable[UUID] | None,
        analysis_ids: Iterable[UUID] | None,
    ) -> tuple[list[UUID], list[UUID]]:
        resolved_dataset_ids = unique_ids(dataset_ids)
        resolved_analysis_ids = unique_ids(analysis_ids)
        for dataset_id in resolved_dataset_ids:
            dataset = self.datasets.get_dataset(dataset_id)
            if dataset.project_id != project_id:
                raise ValidationError("Supporting datasets must belong to the same project.")
        for analysis_id in resolved_analysis_ids:
            analysis = self.analyses.get_analysis(analysis_id)
            if analysis.project_id != project_id:
                raise ValidationError("Supporting analyses must belong to the same project.")
        return resolved_dataset_ids, resolved_analysis_ids

    def _resolve_claim_question_links(
        self,
        project_id: UUID,
        question_ids: Iterable[UUID] | None,
    ) -> list[UUID]:
        resolved_question_ids = unique_ids(question_ids)
        for question_id in resolved_question_ids:
            question = self.questions.get_question(question_id)
            if question.project_id != project_id:
                raise ValidationError("Answered questions must belong to the same project.")
        return resolved_question_ids


def _support_links_editable(current: ClaimStatus, next_status: ClaimStatus) -> bool:
    """Support links change while proposed, or in the PATCH that resolves testing to supported.

    The second case is deliberate: a testing prediction can only be resolved
    with the evidence that tested it, and that evidence did not exist when the
    claim entered testing. Every other locked field stays proposed-only.
    """

    if current == ClaimStatus.PROPOSED:
        return True
    return current == ClaimStatus.TESTING and next_status == ClaimStatus.SUPPORTED


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_external_citations(
    citations: Iterable[ExternalArtifactReference] | None,
) -> list[ExternalArtifactReference]:
    normalized: list[ExternalArtifactReference] = []
    seen: set[tuple[str, str, str]] = set()
    for citation in citations or []:
        item = ExternalArtifactReference.model_validate(citation)
        reason = external_artifact_uri_validation_error(item.uri)
        if reason is not None:
            raise ValidationError(reason)
        key = (item.kind.value, item.source_system, item.uri)
        if key in seen:
            raise ValidationError("Duplicate external citation reference on claim.")
        seen.add(key)
        normalized.append(item)
    return normalized


def _ensure_claim_edge_would_not_cycle(
    edges: Iterable[ClaimEdge],
    *,
    claim_id: UUID,
    target_claim_id: UUID,
) -> None:
    adjacency: dict[UUID, set[UUID]] = {}
    for edge in edges:
        adjacency.setdefault(edge.claim_id, set()).add(edge.target_claim_id)
    stack = [target_claim_id]
    seen: set[UUID] = set()
    while stack:
        current = stack.pop()
        if current == claim_id:
            raise ValidationError("Claim edge would create a cycle.")
        if current in seen:
            continue
        seen.add(current)
        stack.extend(adjacency.get(current, set()))
