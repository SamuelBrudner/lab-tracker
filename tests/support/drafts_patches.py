"""Provider responses for note, batch and note-link drafts."""

from __future__ import annotations

import json
from typing import Any


def draft_patch(project_id: str) -> dict[str, Any]:
    return {
        "summary": "Drafted project updates",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [
            {
                "client_ref": "q1",
                "op": "create",
                "entity_type": "question",
                "semantic_type": "suggest_new_question",
                "target_entity_id": None,
                "payload_json": json.dumps(
                    {
                        "project_id": project_id,
                        "text": "Does the new whiteboard protocol improve yield?",
                        "question_type": "descriptive",
                        "status": "staged",
                    }
                ),
                "rationale": "The whiteboard states a protocol question.",
                "confidence": 0.82,
                "source_refs": [{"label": "whiteboard", "quote": "improve yield?", "region": None}],
            },
            {
                "client_ref": "note1",
                "op": "create",
                "entity_type": "note",
                "semantic_type": "create_note",
                "target_entity_id": None,
                "payload_json": json.dumps(
                    {
                        "project_id": project_id,
                        "raw_content": "Whiteboard mentions the yield protocol.",
                        "targets": [
                            {
                                "entity_type": "question",
                                "entity_id": {"$ref": "q1"},
                            }
                        ],
                    }
                ),
                "rationale": "Capture the image-derived summary as a note.",
                "confidence": 0.74,
                "source_refs": [{"label": "whiteboard", "quote": "yield protocol", "region": None}],
            },
        ],
    }


def batch_patch(project_id: str) -> dict[str, Any]:
    return {
        "summary": "Batch drafted one question",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [
            {
                "client_ref": "batch_question",
                "op": "create",
                "entity_type": "question",
                "semantic_type": "suggest_new_question",
                "target_entity_id": None,
                "payload_json": json.dumps(
                    {
                        "project_id": project_id,
                        "text": "Do pooled notes support a merged observation?",
                        "question_type": "descriptive",
                        "status": "staged",
                    }
                ),
                "rationale": "Multiple staged notes point at the same follow-up.",
                "confidence": 0.82,
                "source_refs": [],
            }
        ],
    }


def link_note_operation(note_id: str, question_id: str) -> dict[str, Any]:
    return {
        "client_ref": "link1",
        "op": "update",
        "entity_type": "note",
        "semantic_type": "link_note_to_question",
        "target_entity_id": note_id,
        "payload_json": json.dumps(
            {"targets": [{"entity_type": "question", "entity_id": question_id}]}
        ),
        "rationale": "The note is about this question.",
        "confidence": 0.9,
        "source_refs": [],
    }


def link_note_update_draft(note_id: str, question_id: str) -> dict[str, Any]:
    """A one-operation draft that UPDATES a note to target an existing question."""
    return {
        "summary": "link the note to the question",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [link_note_operation(note_id, question_id)],
    }
