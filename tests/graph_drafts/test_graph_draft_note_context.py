from __future__ import annotations

import json

from fastapi.testclient import TestClient

from tests.support.drafts import create_project
from tests.support.drafts_providers import FakeDraftClient


def test_graph_context_packet_includes_selected_targets_and_recent_neighborhood(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    parent_question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "How do plume statistics shape navigation?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    child_question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can flies climb temporal odor gradients?",
            "question_type": "hypothesis_driven",
            "status": "active",
            "parent_question_ids": [parent_question["question_id"]],
        },
        headers=admin_auth_headers,
    ).json()["data"]
    recent_note = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Earlier Rig 2 note about smoother plume condition.",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    session = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    dataset = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": child_question["question_id"],
            "commit_manifest": {"source_session_id": session["session_id"]},
            "status": "staged",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    analysis = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset["dataset_id"]],
            "method_hash": "turning-after-pulse",
            "code_version": "abc123",
            "status": "staged",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    claim = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Turning appears stronger after pulse onset.",
            "confidence": 62,
            "status": "proposed",
            "supported_by_dataset_ids": [dataset["dataset_id"]],
            "supported_by_analysis_ids": [analysis["analysis_id"]],
        },
        headers=admin_auth_headers,
    ).json()["data"]
    visualization = client.post(
        "/visualizations",
        json={
            "analysis_id": analysis["analysis_id"],
            "viz_type": "timeseries",
            "file_path": "plots/turning-after-pulse.png",
            "caption": "Turning after pulse onset.",
            "related_claim_ids": [claim["claim_id"]],
        },
        headers=admin_auth_headers,
    ).json()["data"]
    note_upload = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "targets": json.dumps(
                [
                    {
                        "entity_type": "question",
                        "entity_id": child_question["question_id"],
                    },
                    {"entity_type": "session", "entity_id": session["session_id"]},
                    {"entity_type": "dataset", "entity_id": dataset["dataset_id"]},
                ]
            ),
            "metadata": json.dumps(
                {
                    "capture_source": "mobile_capture",
                    "capture_hint": "Rig 2 Fly 12",
                    "source_file_last_modified_ms": 1769904000000,
                }
            ),
        },
        files={"file": ("rig-note.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=admin_auth_headers,
    )
    assert note_upload.status_code == 201
    note_id = note_upload.json()["data"]["note_id"]
    fake_client = FakeDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        f"/notes/{note_id}/graph-drafts",
        json={"user_hint": "same gradient protocol as last week"},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    context = response.json()["data"]["context_packet"]
    assert context["mode"] == "graph_context"
    assert context["user_hint"] == "same gradient protocol as last week"
    assert context["current_user"]["role"] == "admin"
    assert context["project"]["id"] == project_id
    assert context["source_note"]["metadata"]["capture_source"] == "mobile_capture"
    assert context["source_note"]["metadata"]["source_file_name"] == "rig-note.jpg"
    assert (
        context["source_note"]["metadata"]["source_file_last_modified_at"]
        == "2026-02-01T00:00:00+00:00"
    )
    assert context["source_artifacts"][0]["metadata"]["source_file_name"] == "rig-note.jpg"
    assert {
        (target["entity_type"], target["entity_id"]) for target in context["selected_targets"]
    } == {
        ("question", child_question["question_id"]),
        ("session", session["session_id"]),
        ("dataset", dataset["dataset_id"]),
    }
    assert any(
        item["id"] == child_question["question_id"]
        and item["parent_question_ids"] == [parent_question["question_id"]]
        for item in context["active_or_staged_questions"]
    )
    assert any(item["id"] == recent_note["note_id"] for item in context["recent_notes"])
    assert any(item["id"] == session["session_id"] for item in context["recent_sessions"])
    assert any(item["id"] == dataset["dataset_id"] for item in context["recent_datasets"])
    assert any(item["id"] == analysis["analysis_id"] for item in context["recent_analyses"])
    assert any(item["id"] == claim["claim_id"] for item in context["recent_claims"])
    assert any(item["id"] == visualization["viz_id"] for item in context["recent_visualizations"])
    summary = context["context_summary"]
    assert summary["approximate_size_bytes"] > 0
    assert summary["counts"]["projects"] == 1
    assert summary["counts"]["active_or_staged_questions"] == 2
    assert summary["counts"]["recent_notes"] >= 1
    assert summary["counts"]["recent_sessions"] >= 1
    assert summary["counts"]["recent_datasets"] >= 1
    assert summary["counts"]["recent_analyses"] >= 1
    assert summary["counts"]["recent_claims"] >= 1
    assert summary["counts"]["recent_visualizations"] >= 1
    assert summary["counts"]["known_aliases"] >= 1
    assert summary["source_artifact_counts"] == {"image": 1}
    assert {
        (target["entity_type"], target["entity_id"]) for target in summary["selected_targets"]
    } == {
        ("question", child_question["question_id"]),
        ("session", session["session_id"]),
        ("dataset", dataset["dataset_id"]),
    }
    assert all(target["label"] for target in summary["selected_targets"])
    assert fake_client.calls[0]["graph_context"] == context
    assert fake_client.calls[0]["user_hint"] == "same gradient protocol as last week"


def test_graph_context_packet_includes_open_predictions_with_interpretation(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does the pulse increase turning?",
            "question_type": "hypothesis_driven",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    prediction = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Turning will increase after the pulse.",
            "confidence": 55,
            "status": "proposed",
            "falsification_criteria": "No turning change in the committed dataset.",
            "answers_question_ids": [question["question_id"]],
        },
        headers=admin_auth_headers,
    ).json()["data"]
    unanchored = client.post(
        "/claims",
        json={"project_id": project_id, "statement": "A loose remark.", "confidence": 30},
        headers=admin_auth_headers,
    ).json()["data"]
    dataset = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question["question_id"],
            "commit_manifest": {"files": [{"path": "turning.csv", "checksum": "abc"}]},
            "status": "committed",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    assert dataset["status"] == "committed"
    note_id = _text_note(client, admin_auth_headers, project_id=project_id, raw_content="pulse run")
    fake_client = FakeDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(f"/notes/{note_id}/graph-drafts", json={}, headers=admin_auth_headers)

    assert response.status_code == 201, response.text
    context = response.json()["data"]["context_packet"]
    open_predictions = {item["id"]: item for item in context["open_predictions"]}
    assert set(open_predictions) == {prediction["claim_id"]}
    open_prediction = open_predictions[prediction["claim_id"]]
    assert open_prediction["status"] == "proposed"
    assert open_prediction["effective_status"] == "proposed"
    assert open_prediction["pre_registered"] is True
    assert open_prediction["answers_question_ids"] == [question["question_id"]]
    assert open_prediction["falsification_criteria"] == (
        "No turning change in the committed dataset."
    )
    assert open_prediction["verification_plan"] is None
    assert open_prediction["refuting_outcome"] is None
    assert "selection_reason" not in open_prediction
    recent_claims = {item["id"]: item for item in context["recent_claims"]}
    assert recent_claims[unanchored["claim_id"]]["effective_status"] == "proposed"
    assert recent_claims[unanchored["claim_id"]]["pre_registered"] is False
    assert recent_claims[prediction["claim_id"]]["pre_registered"] is True
    for item in recent_claims.values():
        assert {
            "effective_status",
            "superseded_by_claim_id",
            "contested_by_claim_ids",
            "invalidated_by_node_id",
            "pre_registered",
        } <= set(item)
    assert context["context_summary"]["counts"]["open_predictions"] == 1


def test_graph_context_packet_includes_supersession_aliases(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    source_question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does lifecycle nuance explain the ATF4 phenotype?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    refactor = client.post(
        f"/questions/{source_question['question_id']}/refactor",
        json={
            "replacement": {
                "text": "Which ATF4 arbitration comparison is testable first?",
                "question_type": "hypothesis_driven",
                "status": "active",
            },
            "reason": "Use a narrower, testable current framing.",
        },
        headers=admin_auth_headers,
    )
    assert refactor.status_code == 201
    replacement_question = refactor.json()["data"]["replacement_question"]
    note_upload = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "targets": json.dumps(
                [
                    {
                        "entity_type": "question",
                        "entity_id": source_question["question_id"],
                    }
                ]
            ),
        },
        files={"file": ("atf4-note.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=admin_auth_headers,
    )
    assert note_upload.status_code == 201
    fake_client = FakeDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        f"/notes/{note_upload.json()['data']['note_id']}/graph-drafts",
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    context = response.json()["data"]["context_packet"]
    active_question_ids = {item["id"] for item in context["active_or_staged_questions"]}
    assert replacement_question["question_id"] in active_question_ids
    assert source_question["question_id"] not in active_question_ids
    assert any(
        alias["entity_type"] == "question"
        and alias["entity_id"] == replacement_question["question_id"]
        and alias.get("superseded_entity_id") == source_question["question_id"]
        and alias.get("relationship") == "superseded_alias_for_replacement"
        and source_question["text"] in alias["aliases"]
        for alias in context["known_aliases"]
    )
    assert fake_client.calls[0]["graph_context"] == context


_SELECTION_REASONS = {"active_floor", "staged_fill", "recent", "alias_match"}


_NOTE_PACKET_SELECTED_LISTS = (
    "active_or_staged_questions",
    "recent_sessions",
    "recent_datasets",
    "recent_notes",
    "recent_analyses",
    "recent_claims",
    "recent_visualizations",
    "recent_goals",
    "exploration_nodes",
    "cue_matched",
    "known_aliases",
    "unresolved_recent_captures",
)


def _text_note(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    raw_content: str,
) -> str:
    response = client.post(
        "/notes",
        json={"project_id": project_id, "raw_content": raw_content},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["note_id"]


def test_note_context_packet_includes_cue_matches(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    older_question = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does kynurenine depletion abolish turning?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]
    note_id = _text_note(client, admin_auth_headers, project_id, "kynurenine assay rig 2")
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient()

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201, response.text
    context = response.json()["data"]["context_packet"]
    assert context["cue_terms"] == ["kynurenine", "assay"]
    matched = [
        item
        for item in context["cue_matched"]
        if item["entity_type"] == "question" and item["id"] == older_question["question_id"]
    ]
    assert len(matched) == 1
    assert matched[0]["selection_reason"] == "cue_match:kynurenine"
    assert matched[0]["label"] == "Does kynurenine depletion abolish turning?"
    assert context["context_summary"]["cue_terms"] == ["kynurenine", "assay"]
    assert context["context_summary"]["counts"]["cue_matched"] == len(context["cue_matched"])


def test_note_context_packet_tags_selection_reasons(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does kynurenine depletion abolish turning?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    )
    unresolved_capture = client.post(
        "/notes/upload-file",
        data={
            "project_id": project_id,
            "metadata": json.dumps({"capture_source": "mobile_capture"}),
        },
        files={"file": ("rig-note.jpg", b"fake-image-bytes", "image/jpeg")},
        headers=admin_auth_headers,
    )
    assert unresolved_capture.status_code == 201, unresolved_capture.text
    note_id = _text_note(client, admin_auth_headers, project_id, "kynurenine assay rig 2")
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient()

    response = client.post(f"/notes/{note_id}/graph-drafts", headers=admin_auth_headers)

    assert response.status_code == 201, response.text
    context = response.json()["data"]["context_packet"]
    assert context["active_or_staged_questions"]
    assert context["recent_notes"]
    assert context["cue_matched"]
    assert context["known_aliases"]
    assert context["unresolved_recent_captures"]
    for key in _NOTE_PACKET_SELECTED_LISTS:
        for item in context[key]:
            reason = item["selection_reason"]
            assert reason in _SELECTION_REASONS or reason.startswith("cue_match:"), (key, item)
    assert all(item["captured_by_current_user"] is True for item in context["recent_notes"])
    slot_fill = context["context_summary"]["slot_fill"]
    assert slot_fill["active_floor"] == len(context["active_or_staged_questions"])
    assert slot_fill["cue_match"] == len(context["cue_matched"])
    assert slot_fill["alias_match"] == len(context["known_aliases"])
