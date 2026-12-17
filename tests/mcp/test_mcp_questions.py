"""Questions created over HTTP and viewed or moved through the MCP tools."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from lab_tracker.mcp_tools import read, write
from tests.support.mcp import in_process_mcp


@pytest.fixture
def project(client: TestClient, admin_auth_headers) -> str:
    client.headers.update(admin_auth_headers)
    response = client.post("/projects", json={"name": "Review questions"})
    assert response.status_code == 201, response.text
    return response.json()["data"]["project_id"]


def _question(
    client: TestClient,
    project: str,
    text: str,
    kind: str = "descriptive",
    *,
    parent: str | None = None,
) -> str:
    result = client.post(
        "/questions",
        json={
            "project_id": project,
            "text": text,
            "question_type": kind,
            "status": "active",
            "parent_question_ids": [parent] if parent else [],
        },
    )
    assert result.status_code == 201, result.text
    return result.json()["data"]["question_id"]


def test_list_questions_by_type(client, admin_auth_headers, project, monkeypatch):
    descriptive = _question(client, project, "What changed?")
    method = _question(client, project, "How can we measure it?", "method_dev")

    with in_process_mcp(client, admin_auth_headers) as tracker:
        monkeypatch.setattr(read, "client_from_env", lambda: tracker)
        try:
            for kind, expected in [("descriptive", descriptive), ("method_dev", method)]:
                response = read.lab_tracker_list_questions(project_id=project, question_type=kind)
                assert [row["question_id"] for row in response["data"]] == [expected]
                assert response["meta"]["total"] == 1
        finally:
            read.close_cached_read_client()


def test_refactor_moves_only_selected_children_and_notes(
    client, admin_auth_headers, project, monkeypatch
):
    parents = [_question(client, project, text) for text in ("Why now?", "Why here?")]
    parent = _question(client, project, "What changed?")
    children = [_question(client, project, text, parent=parent) for text in ["Where?", "When?"]]
    notes = []
    for text in ["Location", "Time"]:
        note = client.post(
            "/notes",
            json={
                "project_id": project,
                "raw_content": text,
                "targets": [{"entity_type": "question", "entity_id": parent}],
            },
        )
        assert note.status_code == 201, note.text
        notes.append(note.json()["data"]["note_id"])

    with in_process_mcp(client, admin_auth_headers) as tracker:
        monkeypatch.setattr(write, "client_from_env", lambda: tracker)
        response = write.lab_tracker_refactor_question(
            question_id=parent,
            replacement_text="How did the timing change?",
            replacement_question_type="hypothesis_driven",
            replacement_hypothesis="Only the onset changed",
            replacement_parent_question_ids=parents,
            replacement_status="active",
            reason="Separate time from location.",
            child_question_ids_to_reparent=[children[1]],
            note_ids_to_retarget=[notes[1]],
        )
    replacement = response["data"]["replacement_question"]["question_id"]
    saved = client.get(f"/questions/{parent}").json()["data"]
    assert saved["superseded_by_question_id"] == replacement
    current = client.get(f"/questions/{replacement}").json()["data"]
    assert current["hypothesis"] == "Only the onset changed"
    assert sorted(current["parent_question_ids"]) == sorted(parents)
    for child, note_id, expected in zip(children, notes, [parent, replacement], strict=True):
        question = client.get(f"/questions/{child}").json()["data"]
        assert question["parent_question_ids"] == [expected]
        targets = client.get(f"/notes/{note_id}").json()["data"]["targets"]
        assert [(t["entity_type"], t["entity_id"]) for t in targets] == [("question", expected)]
