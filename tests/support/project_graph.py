"""A linked project created through public endpoints for graph and MCP tests."""

from __future__ import annotations

from fastapi.testclient import TestClient


def create_project_graph(
    client: TestClient,
    headers: dict[str, str],
) -> dict[str, str]:
    project_id = client.post(
        "/projects",
        json={"name": "Project graph"},
        headers=headers,
    ).json()["data"]["project_id"]
    root_question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": 'Can "escape" survive?\nYes',
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    child_question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "What evidence is linked?",
            "question_type": "hypothesis_driven",
            "status": "active",
            "parent_question_ids": [root_question_id],
        },
        headers=headers,
    ).json()["data"]["question_id"]
    refactor = client.post(
        f"/questions/{root_question_id}/refactor",
        json={
            "replacement": {
                "text": "Can escaped labels be rendered?",
                "question_type": "descriptive",
                "status": "active",
            },
            "child_question_ids_to_reparent": [child_question_id],
            "reason": "Tighter wording.",
        },
        headers=headers,
    ).json()["data"]
    replacement_question_id = refactor["replacement_question"]["question_id"]
    scientific_session_id = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "scientific",
            "primary_question_id": child_question_id,
        },
        headers=headers,
    ).json()["data"]["session_id"]
    source_session_id = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
        },
        headers=headers,
    ).json()["data"]["session_id"]
    note_id = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Figure note",
            "targets": [{"entity_type": "question", "entity_id": child_question_id}],
        },
        headers=headers,
    ).json()["data"]["note_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": child_question_id,
            "secondary_question_ids": [replacement_question_id],
            "status": "committed",
            "commit_manifest": {
                "files": [{"path": "raw/data.csv", "checksum": "abc"}],
                "source_session_id": source_session_id,
            },
        },
        headers=headers,
    ).json()["data"]["dataset_id"]
    analysis_id = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-1",
            "code_version": "code-1",
            "status": "committed",
        },
        headers=headers,
    ).json()["data"]["analysis_id"]
    claim_id = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Evidence supports the claim.",
            "confidence": 77,
            "status": "supported",
            "supported_by_dataset_ids": [dataset_id],
            "supported_by_analysis_ids": [analysis_id],
            "answers_question_ids": [child_question_id],
        },
        headers=headers,
    ).json()["data"]["claim_id"]
    decision_node_id = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "node_type": "decision",
            "title": "Trust the linked evidence chain",
            "target": {"entity_type": "claim", "entity_id": claim_id},
            "choice": "Use the committed analysis",
            "alternatives_considered": ["Wait for more data"],
            "rationale": "The dataset and analysis are already linked.",
        },
        headers=headers,
    ).json()["data"]["node_id"]
    dead_end_node_id = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "node_type": "dead_end",
            "title": "Discard unlinked side analysis",
            "target": {"entity_type": "dataset", "entity_id": dataset_id},
            "evidence_refs": [{"entity_type": "claim", "entity_id": claim_id}],
            "hypothesis": "The side analysis would strengthen the claim.",
            "failure_mode": "It did not reuse the committed dataset.",
            "lesson": "Keep the graph spine intact before interpreting figures.",
            "parent_node_ids": [decision_node_id],
        },
        headers=headers,
    ).json()["data"]["node_id"]
    pivot_node_id = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "node_type": "pivot",
            "title": "Pivot back to the linked analysis",
            "target": {"entity_type": "claim", "entity_id": claim_id},
            "trigger": "Dead-end side analysis",
            "rationale": "The retained graph has a complete support path.",
            "invalidates_claim_id": claim_id,
            "parent_node_ids": [dead_end_node_id],
            "also_depends_on_node_ids": [decision_node_id],
        },
        headers=headers,
    ).json()["data"]["node_id"]
    viz_id = client.post(
        "/visualizations",
        json={
            "analysis_id": analysis_id,
            "viz_type": "line plot",
            "file_path": "figures/plot.png",
            "caption": "Main figure",
            "related_claim_ids": [claim_id],
        },
        headers=headers,
    ).json()["data"]["viz_id"]
    goal_id = client.post(
        f"/projects/{project_id}/goals",
        json={
            "goal_type": "paper",
            "title": "Graph paper",
            "attributes": {"target_venue": "Neuron"},
        },
        headers=headers,
    ).json()["data"]["goal_id"]
    goal_link_response = client.post(
        f"/goals/{goal_id}/links",
        json={
            "entity_type": "visualization",
            "entity_id": viz_id,
            "relation": "candidate_figure",
            "slot": "Figure 3",
        },
        headers=headers,
    )
    assert goal_link_response.status_code == 201
    goal_link_id = goal_link_response.json()["data"]["link_id"]
    return {
        "analysis_id": analysis_id,
        "child_question_id": child_question_id,
        "claim_id": claim_id,
        "dataset_id": dataset_id,
        "dead_end_node_id": dead_end_node_id,
        "decision_node_id": decision_node_id,
        "goal_id": goal_id,
        "goal_link_id": goal_link_id,
        "note_id": note_id,
        "project_id": project_id,
        "pivot_node_id": pivot_node_id,
        "replacement_question_id": replacement_question_id,
        "root_question_id": root_question_id,
        "scientific_session_id": scientific_session_id,
        "source_session_id": source_session_id,
        "viz_id": viz_id,
    }


def two_results(
    client: TestClient, headers: dict[str, str]
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Create independent evidence for two questions in the same project."""

    def create(path: str, key: str, **fields: object) -> str:
        response = client.post(path, json=fields, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()["data"][key]

    project = create("/projects", "project_id", name="Independent results")

    def result(title: str) -> dict[str, str]:
        question = create(
            "/questions",
            "question_id",
            project_id=project,
            text=title + "?",
            status="active",
            question_type="descriptive",
        )
        dataset = create(
            "/datasets",
            "dataset_id",
            project_id=project,
            primary_question_id=question,
            status="committed",
            commit_manifest={"files": [{"path": title + ".csv", "checksum": "sum-" + title}]},
        )
        analysis = create(
            "/analyses",
            "analysis_id",
            project_id=project,
            dataset_ids=[dataset],
            code_version="v1",
            method_hash="method",
            status="committed",
        )
        claim = create(
            "/claims",
            "claim_id",
            project_id=project,
            statement=title,
            confidence=80,
            status="supported",
            supported_by_dataset_ids=[dataset],
            supported_by_analysis_ids=[analysis],
            answers_question_ids=[question],
        )
        figure = create(
            "/visualizations",
            "viz_id",
            analysis_id=analysis,
            viz_type="line",
            file_path=title + ".png",
            related_claim_ids=[claim],
        )
        return dict(
            question_id=question,
            dataset_id=dataset,
            analysis_id=analysis,
            claim_id=claim,
            viz_id=figure,
        )

    return project, result("East"), result("West")
