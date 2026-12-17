"""Sessions on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import SessionService, SessionSuggestionService


class SessionsApiMixin:
    create_session = tracked(
        lambda api: api.sessions,
        SessionService.create_session,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.SESSION,
        resource_id_attr="session_id",
    )

    get_session = expose(lambda api: api.sessions, SessionService.get_session)

    get_session_for_read = expose(lambda api: api.sessions, SessionService.get_session_for_read)

    get_session_by_link_code = expose(
        lambda api: api.sessions, SessionService.get_session_by_link_code
    )

    get_session_by_link_code_for_read = expose(
        lambda api: api.sessions, SessionService.get_session_by_link_code_for_read
    )

    list_sessions = expose(lambda api: api.sessions, SessionService.list_sessions)

    suggest_sessions = expose(
        lambda api: api.session_suggestions, SessionSuggestionService.suggest_sessions
    )

    update_session = tracked(
        lambda api: api.sessions,
        SessionService.update_session,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.SESSION,
        resource_id_arg="session_id",
    )

    delete_session = tracked(
        lambda api: api.sessions,
        SessionService.delete_session,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.SESSION,
        resource_id_arg="session_id",
    )

    register_acquisition_output = tracked(
        lambda api: api.sessions,
        SessionService.register_acquisition_output,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.ACQUISITION_OUTPUT,
        resource_id_attr="output_id",
        project_id_attr=None,
    )

    list_acquisition_outputs = expose(
        lambda api: api.sessions, SessionService.list_acquisition_outputs
    )

    delete_acquisition_output = tracked(
        lambda api: api.sessions,
        SessionService.delete_acquisition_output,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.ACQUISITION_OUTPUT,
        resource_id_arg="output_id",
        project_id_attr=None,
    )

    promote_operational_session = tracked(
        lambda api: api.sessions,
        SessionService.promote_operational_session,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.SESSION,
        resource_id_arg="session_id",
    )

    promote_operational_session_to_dataset = tracked(
        lambda api: api.sessions,
        SessionService.promote_operational_session_to_dataset,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.DATASET,
        resource_id_attr="dataset_id",
    )
