"""Build related records through HTTP for graph, figure and MCP tests."""

from __future__ import annotations

from functools import partial
from typing import Any

from fastapi.testclient import TestClient


def create_record(
    client: TestClient, headers: dict[str, str], path: str, **fields: object
) -> dict[str, Any]:
    response = client.post(path, json=fields, headers=headers)
    assert response.status_code == 201, (
        f"POST {path} returned {response.status_code}: {response.text}"
    )
    return response.json()["data"]


def create_project(client: TestClient, headers: dict[str, str], name: str = "Test project") -> str:
    return create_record(client, headers, "/projects", name=name)["project_id"]


def create_question(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    *,
    text: str,
    status: str = "active",
) -> str:
    return create_record(
        client,
        headers,
        "/questions",
        project_id=project_id,
        text=text,
        question_type="descriptive",
        status=status,
    )["question_id"]


class ProjectRecords:
    """Create linked records under one project and read their filtered lists."""

    def __init__(self, client: TestClient, headers: dict[str, str], name: str):
        self.client = client
        self.headers = headers
        self.project_id = create_project(client, headers, name)

    def create(self, path: str, **fields: object) -> dict[str, Any]:
        return create_record(self.client, self.headers, path, project_id=self.project_id, **fields)

    def question(self, text: str) -> str:
        return create_question(self.client, self.headers, self.project_id, text=text)

    def dataset(self, question_id: str, **fields: object) -> str:
        return self.create("/datasets", primary_question_id=question_id, **fields)["dataset_id"]

    def analysis(
        self, label: str, dataset_ids: list[str], *, code_version: str = "v1", **fields: object
    ) -> dict[str, Any]:
        return self.create(
            "/analyses",
            dataset_ids=dataset_ids,
            method_hash=f"{label}-method",
            code_version=code_version,
            **fields,
        )

    def page(self, path: str, *, total: int, **filters: Any) -> list[dict[str, Any]]:
        response = self.client.get(path, params=filters, headers=self.headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["meta"]["total"] == total, (path, filters, body["meta"])
        return body["data"]


def create_question_lineage(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    """Replace a parent question and move its child to the replacement."""
    create = partial(create_record, client, headers)
    project_id = create_project(client, headers, "Project graph")
    root_question_id = create(
        "/questions",
        project_id=project_id,
        text='Can "escape" survive?\nYes',
        question_type="descriptive",
        status="active",
    )["question_id"]
    child_question_id = create(
        "/questions",
        project_id=project_id,
        text="What evidence is linked?",
        question_type="hypothesis_driven",
        status="active",
        parent_question_ids=[root_question_id],
    )["question_id"]
    refactor = create(
        f"/questions/{root_question_id}/refactor",
        replacement={
            "text": "Can escaped labels be rendered?",
            "question_type": "descriptive",
            "status": "active",
        },
        child_question_ids_to_reparent=[child_question_id],
        reason="Tighter wording.",
    )
    return {
        "project_id": project_id,
        "root_question_id": root_question_id,
        "child_question_id": child_question_id,
        "replacement_question_id": refactor["replacement_question"]["question_id"],
    }


def create_evidence_graph(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    """Link a question to a session, a dataset, an analysis and a goal figure."""
    ids = create_question_lineage(client, headers)
    create = partial(create_record, client, headers)
    project_id = ids["project_id"]
    child_question_id = ids["child_question_id"]
    scientific_session_id = create(
        "/sessions",
        project_id=project_id,
        session_type="scientific",
        primary_question_id=child_question_id,
    )["session_id"]
    source_session_id = create("/sessions", project_id=project_id, session_type="operational")[
        "session_id"
    ]
    note_id = create(
        "/notes",
        project_id=project_id,
        raw_content="Figure note",
        targets=[{"entity_type": "question", "entity_id": child_question_id}],
    )["note_id"]
    dataset_id = create(
        "/datasets",
        project_id=project_id,
        primary_question_id=child_question_id,
        secondary_question_ids=[ids["replacement_question_id"]],
        status="committed",
        commit_manifest={
            "files": [{"path": "raw/data.csv", "checksum": "abc"}],
            "source_session_id": source_session_id,
        },
    )["dataset_id"]
    analysis_id = create(
        "/analyses",
        project_id=project_id,
        dataset_ids=[dataset_id],
        method_hash="method-1",
        code_version="code-1",
        status="committed",
    )["analysis_id"]
    claim_id = create(
        "/claims",
        project_id=project_id,
        statement="Evidence supports the claim.",
        confidence=77,
        status="supported",
        supported_by_dataset_ids=[dataset_id],
        supported_by_analysis_ids=[analysis_id],
        answers_question_ids=[child_question_id],
    )["claim_id"]
    viz_id = create(
        "/visualizations",
        analysis_id=analysis_id,
        viz_type="line plot",
        file_path="figures/plot.png",
        caption="Main figure",
        related_claim_ids=[claim_id],
    )["viz_id"]
    goal_id = create(
        f"/projects/{project_id}/goals",
        goal_type="paper",
        title="Graph paper",
        attributes={"target_venue": "Neuron"},
    )["goal_id"]
    goal_link_id = create(
        f"/goals/{goal_id}/links",
        entity_type="visualization",
        entity_id=viz_id,
        relation="candidate_figure",
        slot="Figure 3",
    )["link_id"]
    return {
        **ids,
        "analysis_id": analysis_id,
        "claim_id": claim_id,
        "dataset_id": dataset_id,
        "goal_id": goal_id,
        "goal_link_id": goal_link_id,
        "note_id": note_id,
        "scientific_session_id": scientific_session_id,
        "source_session_id": source_session_id,
        "viz_id": viz_id,
    }


def create_project_graph(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    """Add the decision, dead end and pivot to the linked evidence."""
    ids = create_evidence_graph(client, headers)
    create = partial(create_record, client, headers)
    project_id = ids["project_id"]
    claim_id = ids["claim_id"]
    decision_node_id = create(
        "/exploration-nodes",
        project_id=project_id,
        node_type="decision",
        title="Trust the linked evidence chain",
        target={"entity_type": "claim", "entity_id": claim_id},
        choice="Use the committed analysis",
        alternatives_considered=["Wait for more data"],
        rationale="The dataset and analysis are already linked.",
    )["node_id"]
    dead_end_node_id = create(
        "/exploration-nodes",
        project_id=project_id,
        node_type="dead_end",
        title="Discard unlinked side analysis",
        target={"entity_type": "dataset", "entity_id": ids["dataset_id"]},
        evidence_refs=[{"entity_type": "claim", "entity_id": claim_id}],
        hypothesis="The side analysis would strengthen the claim.",
        failure_mode="It did not reuse the committed dataset.",
        lesson="Keep the graph spine intact before interpreting figures.",
        parent_node_ids=[decision_node_id],
    )["node_id"]
    pivot_node_id = create(
        "/exploration-nodes",
        project_id=project_id,
        node_type="pivot",
        title="Pivot back to the linked analysis",
        target={"entity_type": "claim", "entity_id": claim_id},
        trigger="Dead-end side analysis",
        rationale="The retained graph has a complete support path.",
        invalidates_claim_id=claim_id,
        parent_node_ids=[dead_end_node_id],
        also_depends_on_node_ids=[decision_node_id],
    )["node_id"]
    return {
        **ids,
        "decision_node_id": decision_node_id,
        "dead_end_node_id": dead_end_node_id,
        "pivot_node_id": pivot_node_id,
    }


def two_results(
    client: TestClient, headers: dict[str, str]
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Create independent evidence for two questions in the same project."""

    project = create_project(client, headers, "Independent results")
    return (
        project,
        create_result(client, headers, project, "East"),
        create_result(client, headers, project, "West"),
    )


def create_result(
    client: TestClient, headers: dict[str, str], project: str, title: str
) -> dict[str, str]:
    """Save a question and one linked dataset, analysis, claim and figure for an author."""

    def create(path: str, key: str, **fields: object) -> str:
        return create_record(client, headers, path, **fields)[key]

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
