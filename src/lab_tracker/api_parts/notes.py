"""Notes on the public LabTrackerAPI."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING
from uuid import UUID

from lab_tracker.api_parts._base import _elapsed_ms, expose, tracked
from lab_tracker.auth import AuthContext
from lab_tracker.models import (
    Note,
    UsageEventOutcome,
    UsageEventResourceType,
    UsageEventVerb,
)
from lab_tracker.services import NoteService, ServiceContext


class NotesApiMixin:
    if TYPE_CHECKING:
        notes: NoteService
        _service_context: ServiceContext

        def record_usage_event(
            self,
            *,
            verb: UsageEventVerb,
            resource_type: UsageEventResourceType,
            resource_id: UUID,
            project_id: UUID,
            actor: AuthContext | None,
            outcome: UsageEventOutcome = UsageEventOutcome.OK,
            duration_ms: int,
        ) -> None: ...

    create_note = tracked(
        lambda api: api.notes,
        NoteService.create_note,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_attr="note_id",
    )

    create_note_result = tracked(
        lambda api: api.notes,
        NoteService.create_note_result,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_attr="note_id",
    )

    store_note_raw_asset = expose(lambda api: api.notes, NoteService.store_note_raw_asset)

    find_note_by_client_capture_id = expose(
        lambda api: api.notes, NoteService.find_note_by_client_capture_id
    )

    upload_note_raw = tracked(
        lambda api: api.notes,
        NoteService.upload_note_raw,
        verb=UsageEventVerb.UPLOAD,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_attr="note_id",
    )

    upload_note_raw_result = tracked(
        lambda api: api.notes,
        NoteService.upload_note_raw_result,
        verb=UsageEventVerb.UPLOAD,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_attr="note_id",
    )

    def auto_transcribe_voice_note(
        self, note_id: UUID, *, transcription_client: object, actor: AuthContext | None = None
    ) -> Note:
        """Run the multi-transaction automatic path without a wide DB lock."""

        started_at = time.perf_counter()
        attempted_note: Note | None = None

        def mark_provider_call(note: Note) -> None:
            nonlocal attempted_note
            attempted_note = note

        try:
            note, provider_called = self.notes.auto_transcribe_voice_note(
                note_id,
                transcription_client=transcription_client,
                actor=actor,
                on_provider_call=mark_provider_call,
            )
        except Exception:
            if attempted_note is not None:
                self.record_usage_event(
                    verb=UsageEventVerb.TRANSCRIBE,
                    resource_type=UsageEventResourceType.NOTE,
                    resource_id=attempted_note.note_id,
                    project_id=attempted_note.project_id,
                    actor=actor,
                    outcome=UsageEventOutcome.ERROR,
                    duration_ms=_elapsed_ms(started_at),
                )
            raise
        if provider_called:
            self.record_usage_event(
                verb=UsageEventVerb.TRANSCRIBE,
                resource_type=UsageEventResourceType.NOTE,
                resource_id=note.note_id,
                project_id=note.project_id,
                actor=actor,
                duration_ms=_elapsed_ms(started_at),
            )
        return note

    transcribe_voice_note = tracked(
        lambda api: api.notes,
        NoteService.transcribe_voice_note,
        verb=UsageEventVerb.TRANSCRIBE,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_attr="note_id",
    )

    get_note = expose(lambda api: api.notes, NoteService.get_note)

    get_note_for_read = expose(lambda api: api.notes, NoteService.get_note_for_read)

    list_notes = expose(lambda api: api.notes, NoteService.list_notes)

    update_note = tracked(
        lambda api: api.notes,
        NoteService.update_note,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_arg="note_id",
    )

    archive_note = tracked(
        lambda api: api.notes,
        NoteService.archive_note,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_arg="note_id",
    )

    download_note_raw = expose(lambda api: api.notes, NoteService.download_note_raw)

    stream_note_raw = expose(lambda api: api.notes, NoteService.stream_note_raw)

    read_note_raw_text = expose(lambda api: api.notes, NoteService.read_note_raw_text)

    delete_note = tracked(
        lambda api: api.notes,
        NoteService.delete_note,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.NOTE,
        resource_id_arg="note_id",
    )

    def search_notes(
        self,
        query: str,
        *,
        project_id: UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Note]:
        repository = self._service_context.active_repository()
        notes, _ = repository.query_notes(
            project_id=project_id,
            search=query,
            limit=limit,
            offset=offset,
        )
        return notes
