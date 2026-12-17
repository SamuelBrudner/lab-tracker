"""Questions on the public LabTrackerAPI."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import (
    Question,
    QuestionRefactor,
    UsageEventResourceType,
    UsageEventVerb,
)
from lab_tracker.services import QuestionService, ServiceContext


class QuestionsApiMixin:
    if TYPE_CHECKING:
        _service_context: ServiceContext

    create_question = tracked(
        lambda api: api.questions,
        QuestionService.create_question,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.QUESTION,
        resource_id_attr="question_id",
    )

    create_question_result = tracked(
        lambda api: api.questions,
        QuestionService.create_question_result,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.QUESTION,
        resource_id_attr="question_id",
    )

    get_question = expose(lambda api: api.questions, QuestionService.get_question)

    get_question_for_read = expose(lambda api: api.questions, QuestionService.get_question_for_read)

    list_questions = expose(lambda api: api.questions, QuestionService.list_questions)

    list_questions_filtered = expose(
        lambda api: api.questions, QuestionService.list_questions_filtered
    )

    update_question = tracked(
        lambda api: api.questions,
        QuestionService.update_question,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.QUESTION,
        resource_id_arg="question_id",
    )

    list_question_refactors = expose(
        lambda api: api.questions, QuestionService.list_question_refactors
    )

    def list_question_refactors_page(
        self,
        question_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[QuestionRefactor], int]:
        """One bounded page of refactor history plus the repository's total."""
        repository = self._service_context.active_repository()
        return repository.query_question_refactors(
            question_id=question_id,
            limit=limit,
            offset=offset,
        )

    refactor_question = tracked(
        lambda api: api.questions,
        QuestionService.refactor_question,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.QUESTION_REFACTOR,
        resource_id_arg="question_id",
        project_id_attr=None,
    )

    delete_question = tracked(
        lambda api: api.questions,
        QuestionService.delete_question,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.QUESTION,
        resource_id_arg="question_id",
    )

    def search_questions(
        self,
        query: str,
        *,
        project_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Question]:
        repository = self._service_context.active_repository()
        questions, _ = repository.query_questions(
            project_id=project_id,
            search=query,
            limit=limit,
            offset=offset,
        )
        return questions
