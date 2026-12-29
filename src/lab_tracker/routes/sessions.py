"""Session and acquisition output routes."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Response
from starlette import status as http_status
from starlette.requests import Request

from lab_tracker.api import LabTrackerAPI
from lab_tracker.instance_url import build_instance_url
from lab_tracker.models import (
    AcquisitionOutput,
    Dataset,
    DatasetStatus,
    EntityType,
    Session,
    SessionStatus,
    SessionType,
    UsageEventResourceType,
)
from lab_tracker.patching import provided_fields
from lab_tracker.qr_svg import build_qr_svg, resolve_public_base_url
from lab_tracker.schemas import (
    AcquisitionOutputCreate,
    Envelope,
    ListEnvelope,
    RequestTimestamp,
    SessionCaptureLink,
    SessionCreate,
    SessionDatasetPromotionRequest,
    SessionPromotionRequest,
    SessionUpdate,
)
from lab_tracker.services.session_suggestions import SessionSuggestionReport

from .shared import (
    CreatedByFilter,
    actor_from_request,
    api_from_request,
    created_by_filter_value,
    ensure_project_read,
    handlers_from_request,
    list_response,
    record_usage_view,
    validate_pagination,
)


def build_sessions_router(api: LabTrackerAPI) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/sessions",
        response_model=Envelope[Session],
        status_code=http_status.HTTP_201_CREATED,
        responses={
            200: {"model": Envelope[Session], "description": "Previously saved record."},
            409: {"description": "The same client_capture_id was used with different data."},
        },
    )
    def create_session(payload: SessionCreate, request: Request, response: Response):
        actor = actor_from_request(request)
        request_api = api_from_request(request, api)
        result = handlers_from_request(request).creates.create_once(
            payload,
            actor=actor,
            kind=EntityType.SESSION,
            create=lambda: request_api.create_session(
                project_id=payload.project_id,
                session_type=payload.session_type,
                primary_question_id=payload.primary_question_id,
                started_at=payload.started_at,
                actor=actor,
            ),
            load=request_api.get_session,
            entity_id=lambda record: record.session_id,
        )
        if result.reused:
            response.status_code = http_status.HTTP_200_OK
        return Envelope(data=result.entity)

    @router.get("/sessions", response_model=ListEnvelope[Session])
    def list_sessions(
        request: Request,
        project_id: UUID | None = None,
        status: SessionStatus | None = None,
        session_type: SessionType | None = None,
        created_by: CreatedByFilter = None,
        since: RequestTimestamp | None = None,
        until: RequestTimestamp | None = None,
        limit: int = 50,
        offset: int = 0,
    ):
        validate_pagination(limit, offset)
        page = handlers_from_request(request).catalogs.list_sessions(
            actor=actor_from_request(request),
            project_id=project_id,
            status=status.value if status is not None else None,
            session_type=session_type.value if session_type is not None else None,
            created_by=created_by_filter_value(created_by),
            since=since,
            until=until,
            limit=limit,
            offset=offset,
        )
        return list_response(
            page.items,
            limit=limit,
            offset=offset,
            total=page.total,
        )

    @router.get(
        "/projects/{project_id}/session-suggestions",
        response_model=Envelope[SessionSuggestionReport],
    )
    def get_session_suggestions(project_id: UUID, request: Request):
        """Suggest session bookkeeping for a project; computed on read, never applied.

        Needs project read access (an unreadable project is a 404). A person
        applies a suggestion through the ordinary session create/update and
        note-target APIs, which need contributor access.
        """
        report = api_from_request(request, api).suggest_sessions(
            project_id,
            actor=actor_from_request(request),
        )
        return Envelope(data=report)

    @router.get("/sessions/by-link/{link_code}", response_model=Envelope[Session])
    def get_session_by_link_code(link_code: str, request: Request):
        session = api_from_request(request, api).get_session_by_link_code_for_read(
            link_code,
            actor=actor_from_request(request),
        )
        record_usage_view(
            request,
            resource_type=UsageEventResourceType.SESSION,
            resource_id=session.session_id,
            project_id=session.project_id,
        )
        return Envelope(data=session)

    @router.get("/sessions/{session_id}", response_model=Envelope[Session])
    def get_session(session_id: UUID, request: Request):
        session = api_from_request(request, api).get_session_for_read(
            session_id,
            actor=actor_from_request(request),
        )
        record_usage_view(
            request,
            resource_type=UsageEventResourceType.SESSION,
            resource_id=session.session_id,
            project_id=session.project_id,
        )
        return Envelope(data=session)

    @router.get(
        "/sessions/{session_id}/capture-link",
        response_model=Envelope[SessionCaptureLink],
    )
    def get_session_capture_link(session_id: UUID, request: Request):
        """A QR-able URL that opens phone capture with this session preselected.

        Read access to the session's project is enough: the link carries no
        credential, and the phone still signs in (or uses its device grant).
        """
        session = api_from_request(request, api).get_session_for_read(
            session_id,
            actor=actor_from_request(request),
        )
        capture_url = build_instance_url(resolve_public_base_url(request), "/app/capture")
        capture_url = (
            f"{capture_url}?project_id={session.project_id}&session_id={session.session_id}"
        )
        return Envelope(
            data=SessionCaptureLink(
                session_id=session.session_id,
                project_id=session.project_id,
                capture_url=capture_url,
                capture_qr_svg=build_qr_svg(capture_url),
            )
        )

    @router.patch("/sessions/{session_id}", response_model=Envelope[Session])
    def update_session(session_id: UUID, payload: SessionUpdate, request: Request):
        actor = actor_from_request(request)
        existing = api_from_request(request, api).get_session(session_id)
        ensure_project_read(request, existing.project_id)
        session = api_from_request(request, api).update_session(
            session_id,
            actor=actor,
            **provided_fields(payload),
        )
        return Envelope(data=session)

    @router.get("/sessions/{session_id}/outputs", response_model=ListEnvelope[AcquisitionOutput])
    def list_session_outputs(
        request: Request,
        session_id: UUID,
        limit: int = 50,
        offset: int = 0,
    ):
        validate_pagination(limit, offset)
        page = handlers_from_request(request).catalogs.list_acquisition_outputs(
            actor=actor_from_request(request),
            session_id=session_id,
            limit=limit,
            offset=offset,
        )
        return list_response(
            page.items,
            limit=limit,
            offset=offset,
            total=page.total,
        )

    @router.post(
        "/sessions/{session_id}/outputs",
        response_model=Envelope[AcquisitionOutput],
        status_code=http_status.HTTP_201_CREATED,
    )
    def create_session_output(
        session_id: UUID,
        payload: AcquisitionOutputCreate,
        request: Request,
    ):
        actor = actor_from_request(request)
        session = api_from_request(request, api).get_session(session_id)
        ensure_project_read(request, session.project_id)
        output = api_from_request(request, api).register_acquisition_output(
            session_id,
            file_path=payload.file_path,
            checksum=payload.checksum,
            size_bytes=payload.size_bytes,
            actor=actor,
        )
        return Envelope(data=output)

    @router.delete("/sessions/{session_id}", response_model=Envelope[Session])
    def delete_session(session_id: UUID, request: Request):
        actor = actor_from_request(request)
        existing = api_from_request(request, api).get_session(session_id)
        ensure_project_read(request, existing.project_id)
        session = api_from_request(request, api).delete_session(session_id, actor=actor)
        return Envelope(data=session)

    @router.post("/sessions/{session_id}/promote", response_model=Envelope[Session])
    def promote_operational_session(
        session_id: UUID,
        payload: SessionPromotionRequest,
        request: Request,
    ):
        actor = actor_from_request(request)
        existing = api_from_request(request, api).get_session(session_id)
        ensure_project_read(request, existing.project_id)
        session = api_from_request(request, api).promote_operational_session(
            session_id,
            primary_question_id=payload.primary_question_id,
            actor=actor,
        )
        return Envelope(data=session)

    @router.post(
        "/sessions/{session_id}/promote-to-dataset",
        response_model=Envelope[Dataset],
        status_code=http_status.HTTP_201_CREATED,
    )
    def promote_operational_session_to_dataset(
        session_id: UUID,
        payload: SessionDatasetPromotionRequest,
        request: Request,
    ):
        actor = actor_from_request(request)
        existing = api_from_request(request, api).get_session(session_id)
        ensure_project_read(request, existing.project_id)
        dataset = api_from_request(request, api).promote_operational_session_to_dataset(
            session_id,
            primary_question_id=payload.primary_question_id,
            secondary_question_ids=payload.secondary_question_ids,
            status=payload.status or DatasetStatus.COMMITTED,
            commit_manifest=payload.commit_manifest,
            actor=actor,
        )
        return Envelope(data=dataset)

    return router
