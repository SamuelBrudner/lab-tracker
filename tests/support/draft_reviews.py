"""Build a pair of saved draft reviews with different decisions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from fastapi.testclient import TestClient

from tests.support.drafts import stage_note
from tests.support.drafts_providers import FakeBatchDraftClient


def _post(client: TestClient, path: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
    response = client.post(path, json=payload, headers=headers)
    assert response.status_code in {200, 201}, f"{path}: {response.text}"
    return response.json()["data"]


def _link_op(note_id: str, question_id: str) -> dict[str, Any]:
    return {
        "client_ref": None,
        "op": "update",
        "entity_type": "note",
        "semantic_type": "link_note_to_question",
        "target_entity_id": note_id,
        "payload_json": json.dumps(
            {"targets": [{"entity_type": "question", "entity_id": question_id}]}
        ),
        "rationale": "The note is about this question.",
        "confidence": 0.9,
        "source_refs": [{"source_note_ids": [note_id]}],
    }


def _create_question_op(project_id: str, client_ref: str, text: str) -> dict[str, Any]:
    return {
        "client_ref": client_ref,
        "op": "create",
        "entity_type": "question",
        "semantic_type": "suggest_new_question",
        "target_entity_id": None,
        "payload_json": json.dumps(
            {
                "project_id": project_id,
                "text": text,
                "question_type": "descriptive",
                "status": "staged",
            }
        ),
        "rationale": "The notes raise a new question.",
        "confidence": 0.8,
        "source_refs": [],
    }


def _patch(
    client: TestClient,
    headers: dict[str, str],
    change_set_id: str,
    operation: dict[str, Any],
    body: dict[str, Any],
) -> None:
    response = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
        json=body,
        headers=headers,
    )
    assert response.status_code == 200, response.text


def _run_batch(
    client: TestClient, headers: dict[str, str], project_id: str, patch: dict[str, Any]
) -> dict[str, Any]:
    client.app.state.graph_draft_client_factory = lambda _settings: FakeBatchDraftClient(patch)
    run = _post(client, "/batches/run-now", {"project_id": project_id}, headers)
    assert run["status"] == "ready", run
    detail = client.get(f"/batches/{run['change_set_id']}", headers=headers)
    assert detail.status_code == 200, detail.text
    return detail.json()["data"]


@dataclass(frozen=True)
class ReviewWalkthrough:
    project_id: str
    first_change_set_id: str
    second_change_set_id: str
    second_created_at: str
    edited_operation_id: str
    plain_operation_id: str
    rejected_operation_id: str


def review_walkthrough(client: TestClient, headers: dict[str, str]) -> ReviewWalkthrough:
    """Two batches: one reviewed op-by-op (edit, reject, leave one) and committed, one bulk."""

    project_id = str(_post(client, "/projects", {"name": "Draft quality"}, headers)["project_id"])
    question_id = str(
        _post(
            client,
            "/questions",
            {"project_id": project_id, "text": "Existing?", "question_type": "descriptive"},
            headers,
        )["question_id"]
    )
    note_a = stage_note(client, headers, project_id, "Gel photo A looked clean.")
    note_b = stage_note(client, headers, project_id, "Voice memo: same gel, lane 2.")
    first = _run_batch(
        client,
        headers,
        project_id,
        {
            "summary": "first",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                _create_question_op(project_id, "q1", "Does lane 2 replicate lane 1?"),
                _link_op(note_a, question_id),
                _link_op(note_b, question_id),
                _create_question_op(project_id, "q2", "Should the gel be re-run?"),
            ],
        },
    )
    plain, edited, rejected, left = sorted(first["operations"], key=lambda op: op["sequence"])
    first_id = str(first["change_set_id"])
    _patch(client, headers, first_id, plain, {"status": "accepted"})
    _patch(
        client,
        headers,
        first_id,
        edited,
        {
            "payload": {**edited["payload"], "metadata": {"reviewed": True}},
            "status": "accepted",
        },
    )
    _patch(client, headers, first_id, rejected, {"status": "rejected", "review_note": "dup"})

    note_c = stage_note(client, headers, project_id, "Second day: lane 3.")
    note_d = stage_note(client, headers, project_id, "Second day: lane 4.")
    second = _run_batch(
        client,
        headers,
        project_id,
        {
            "summary": "second",
            "uncertain_fields": [],
            "clarification_requests": ["Which gel?"],
            "operations": [_link_op(note_c, question_id), _link_op(note_d, question_id)],
        },
    )
    second_id = str(second["change_set_id"])
    assert set(second["source_note_ids"]) == {note_c, note_d}
    accepted_all = client.post(f"/graph-drafts/{second_id}/accept-all", headers=headers)
    assert accepted_all.status_code == 200, accepted_all.text
    committed = client.post(
        f"/graph-drafts/{first_id}/commit", json={"message": "commit first"}, headers=headers
    )
    assert committed.status_code == 200, committed.text
    assert committed.json()["data"]["status"] == "committed"
    return ReviewWalkthrough(
        project_id=project_id,
        first_change_set_id=first_id,
        second_change_set_id=second_id,
        second_created_at=str(second["created_at"]),
        edited_operation_id=str(edited["operation_id"]),
        plain_operation_id=str(plain["operation_id"]),
        rejected_operation_id=str(rejected["operation_id"]),
    )
