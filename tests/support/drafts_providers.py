"""Offline providers for note and batch drafts, with per-instance request history."""

from __future__ import annotations

from typing import Any

from lab_tracker.graph_drafting import GraphDraftingError


class FakeDraftClient:
    model = "fake-gpt"
    transcription_model = "fake-transcribe"

    def __init__(self, patch: dict[str, Any] | None = None, error: str | None = None) -> None:
        self.patch = patch or {
            "summary": "empty",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [],
        }
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.transcription_calls: list[dict[str, Any]] = []
        self.closed = False

    def draft_from_note(
        self,
        *,
        graph_context: dict[str, Any] | None = None,
        user_hint: str | None = None,
        draft_mode: str = "graph_context",
        project_context: dict[str, Any] | None = None,
        source_artifacts: list[dict[str, Any]] | None = None,
        image_bytes: bytes | None = None,
        image_content_type: str | None = None,
        extra_images: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "content_type": image_content_type,
                "draft_mode": draft_mode,
                "graph_context": graph_context,
                "image_bytes": image_bytes,
                "extra_images": extra_images or [],
                "source_artifacts": source_artifacts or [],
                "user_hint": user_hint,
            }
        )
        if self.error:
            raise GraphDraftingError(self.error)
        return self.patch

    def draft_from_image(
        self,
        *,
        image_bytes: bytes,
        content_type: str,
        graph_context: dict[str, Any] | None = None,
        user_hint: str | None = None,
        draft_mode: str = "graph_context",
        project_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "content_type": content_type,
                "draft_mode": draft_mode,
                "graph_context": graph_context,
                "image_bytes": image_bytes,
                "project_context": project_context,
                "user_hint": user_hint,
            }
        )
        if self.error:
            raise GraphDraftingError(self.error)
        return self.patch

    def draft_from_analysis_evidence(
        self,
        *,
        evidence_text: str,
        project_context: dict[str, Any],
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "evidence_text": evidence_text,
                "project_context": project_context,
            }
        )
        if self.error:
            raise GraphDraftingError(self.error)
        return self.patch

    def transcribe_audio(
        self,
        *,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        self.transcription_calls.append(
            {
                "audio_bytes": audio_bytes,
                "content_type": content_type,
                "filename": filename,
                "prompt": prompt,
            }
        )
        return {"text": "Fly 12 tracked better after pulse onset."}

    def close(self) -> None:
        self.closed = True


class FakeBatchDraftClient:
    provider = "fake"
    model = "fake-batch-model"

    def __init__(
        self,
        patch: dict[str, Any] | None = None,
        *,
        fail_attempts: int = 0,
        error: str = "temporary model outage",
    ) -> None:
        self.patch = patch or {
            "summary": "empty",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [],
        }
        self.fail_attempts = fail_attempts
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def draft_from_batch(
        self,
        *,
        batch_context: dict[str, Any],
        user_hint: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"batch_context": batch_context, "user_hint": user_hint})
        if len(self.calls) <= self.fail_attempts:
            raise GraphDraftingError(self.error)
        return self.patch

    def close(self) -> None:
        self.closed = True
