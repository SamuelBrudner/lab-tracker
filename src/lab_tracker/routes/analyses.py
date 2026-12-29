"""Analysis routes."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Response
from starlette import status as http_status
from starlette.requests import Request

from lab_tracker.api import LabTrackerAPI
from lab_tracker.models import Analysis, AnalysisStatus, EntityType, UsageEventResourceType
from lab_tracker.patching import provided_fields
from lab_tracker.schemas import (
    AnalysisCommitRequest,
    AnalysisCommitResult,
    AnalysisCreate,
    AnalysisUpdate,
    Envelope,
    ListEnvelope,
    RequestTimestamp,
)

from .provenance import analysis_provenance_payload, jsonld_response
from .shared import (
    CreatedByFilter,
    actor_from_request,
    analysis_default_status,
    api_from_request,
    created_by_filter_value,
    ensure_project_read,
    handlers_from_request,
    list_response,
    origin_stamp,
    provenance_base_url,
    record_usage_view,
    stamp_kwargs,
    validate_pagination,
    wants_jsonld,
)


def build_analyses_router(api: LabTrackerAPI) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/analyses",
        response_model=Envelope[Analysis],
        status_code=http_status.HTTP_201_CREATED,
        responses={
            200: {"model": Envelope[Analysis], "description": "Previously saved record."},
            409: {"description": "The same client_capture_id was used with different data."},
        },
    )
    def create_analysis(payload: AnalysisCreate, request: Request, response: Response):
        actor = actor_from_request(request)
        request_api = api_from_request(request, api)
        result = handlers_from_request(request).creates.create_once(
            payload,
            actor=actor,
            kind=EntityType.ANALYSIS,
            create=lambda: request_api.create_analysis(
                project_id=payload.project_id,
                dataset_ids=payload.dataset_ids,
                method_hash=payload.method_hash,
                code_version=payload.code_version,
                environment_hash=payload.environment_hash,
                external_artifacts=payload.external_artifacts,
                status=payload.status or analysis_default_status(),
                terminal_reason=payload.terminal_reason,
                actor=actor,
                **stamp_kwargs(origin_stamp(actor, payload.origin)),
            ),
            load=request_api.get_analysis,
            entity_id=lambda record: record.analysis_id,
        )
        if result.reused:
            response.status_code = http_status.HTTP_200_OK
        return Envelope(data=result.entity)

    @router.get("/analyses", response_model=ListEnvelope[Analysis])
    def list_analyses(
        request: Request,
        project_id: UUID | None = None,
        dataset_id: UUID | None = None,
        question_id: UUID | None = None,
        status: AnalysisStatus | None = None,
        created_by: CreatedByFilter = None,
        since: RequestTimestamp | None = None,
        until: RequestTimestamp | None = None,
        recent_first: bool = False,
        limit: int = 50,
        offset: int = 0,
    ):
        validate_pagination(limit, offset)
        page = handlers_from_request(request).catalogs.list_analyses(
            actor=actor_from_request(request),
            project_id=project_id,
            dataset_id=dataset_id,
            question_id=question_id,
            status=status.value if status is not None else None,
            created_by=created_by_filter_value(created_by),
            since=since,
            until=until,
            limit=limit,
            offset=offset,
            recent_first=recent_first,
        )
        return list_response(
            page.items,
            limit=limit,
            offset=offset,
            total=page.total,
        )

    @router.get("/analyses/{analysis_id}", response_model=Envelope[Analysis])
    def get_analysis(analysis_id: UUID, request: Request):
        analysis = api_from_request(request, api).get_analysis_for_read(
            analysis_id,
            actor=actor_from_request(request),
        )
        record_usage_view(
            request,
            resource_type=UsageEventResourceType.ANALYSIS,
            resource_id=analysis.analysis_id,
            project_id=analysis.project_id,
        )
        if wants_jsonld(request):
            return jsonld_response(analysis_provenance_payload(request, api, analysis_id))
        base_url = provenance_base_url(request)
        return Envelope(
            data=analysis,
            meta={"iri": f"{base_url}/analyses/{analysis.analysis_id}"},
        )

    @router.patch("/analyses/{analysis_id}", response_model=Envelope[Analysis])
    def update_analysis(analysis_id: UUID, payload: AnalysisUpdate, request: Request):
        actor = actor_from_request(request)
        existing = api_from_request(request, api).get_analysis(analysis_id)
        ensure_project_read(request, existing.project_id)
        analysis = api_from_request(request, api).update_analysis(
            analysis_id,
            actor=actor,
            **provided_fields(payload),
        )
        return Envelope(data=analysis)

    @router.post("/analyses/{analysis_id}/commit", response_model=Envelope[AnalysisCommitResult])
    def commit_analysis(analysis_id: UUID, payload: AnalysisCommitRequest, request: Request):
        actor = actor_from_request(request)
        existing = api_from_request(request, api).get_analysis(analysis_id)
        ensure_project_read(request, existing.project_id)
        analysis, claims, visualizations = api_from_request(request, api).commit_analysis(
            analysis_id,
            environment_hash=payload.environment_hash,
            external_artifacts=payload.external_artifacts,
            claims=payload.claims,
            visualizations=payload.visualizations,
            actor=actor,
        )
        return Envelope(
            data=AnalysisCommitResult(
                analysis=analysis,
                claims=claims,
                visualizations=visualizations,
            )
        )

    @router.delete("/analyses/{analysis_id}", response_model=Envelope[Analysis])
    def delete_analysis(analysis_id: UUID, request: Request):
        actor = actor_from_request(request)
        analysis = handlers_from_request(request).deletions.delete_analysis(
            analysis_id,
            actor=actor,
        )
        return Envelope(data=analysis)

    return router
