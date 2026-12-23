from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

from lab_tracker.presentation_graphs import (
    PRESENTATION_ONLY_RELATIONSHIPS,
    PROJECT_GRAPH_RELATIONSHIP_ENDPOINTS,
    PresentationGraphManifest,
    load_presentation_graph_manifest,
)
from tests.support.paths import REPO_ROOT
from tests.support.project_graph import create_evidence_graph

MANIFEST_PATH = REPO_ROOT / "docs" / "research-group-presentation-graphs.json"
PPTX_RELATIVE_PATH = Path("docs/presentations/lab-tracker-research-group-presentation.pptx")
PPTX_PATH = REPO_ROOT / PPTX_RELATIVE_PATH


def test_research_group_presentation_graph_manifest_validates() -> None:
    manifest = load_presentation_graph_manifest(MANIFEST_PATH)

    assert isinstance(manifest, PresentationGraphManifest)
    assert manifest.deck_id == "lab-tracker-research-group-presentation"
    assert manifest.pptx_path == PPTX_RELATIVE_PATH.as_posix()
    # The manifest documents only slides with a backend-aligned *native* diagram.
    # Slides 1-2 (title, premise) and the slides that now embed a UI screenshot
    # (capture + first-use-case) carry no native diagram, so the manifest is a
    # subset of the diagram-bearing slides between 3 and 19.
    slide_numbers = sorted(graph.slide_number for graph in manifest.graphs)
    assert len(slide_numbers) == len(set(slide_numbers))
    assert slide_numbers and min(slide_numbers) >= 3 and max(slide_numbers) <= 19
    assert {graph.diagram_id for graph in manifest.graphs} >= {
        "rg-problem-1-missing-question-edge",
        "rg-problem-2-missing-context",
        "rg-problem-3-manual-upkeep",
        "rg-resolution-assistant-context-packet",
        "rg-resolution-draft-operations",
    }


def test_presentation_graph_manifest_aligns_with_current_pptx_slide_count() -> None:
    manifest = load_presentation_graph_manifest(MANIFEST_PATH)

    with ZipFile(PPTX_PATH) as pptx:
        slide_count = len(
            [
                name
                for name in pptx.namelist()
                if name.startswith("ppt/slides/slide") and name.endswith(".xml")
            ]
        )

    # Every documented diagram maps to a real slide in the current deck.
    assert max(graph.slide_number for graph in manifest.graphs) <= slide_count
    assert all(graph.slide_number <= slide_count for graph in manifest.graphs)


def test_problem_and_capture_graphs_encode_backend_relevant_edges() -> None:
    manifest = load_presentation_graph_manifest(MANIFEST_PATH)
    graphs = {graph.diagram_id: graph for graph in manifest.graphs}

    problem_1_missing = {
        edge.relationship
        for edge in graphs["rg-problem-1-missing-question-edge"].edges
        if edge.state == "missing"
    }
    assert problem_1_missing == {
        "dataset_question_primary",
        "note_target_question",
        "session_question",
    }

    problem_3_operations = {
        operation.semantic_type.value
        for operation in graphs["rg-problem-3-manual-upkeep"].operations
    }
    assert problem_3_operations == {
        "link_note_to_question",
        "update_entity",
    }


def test_diagram_relationships_connect_the_same_records_as_the_project_graph(
    client, admin_auth_headers
):
    ids = create_evidence_graph(client, admin_auth_headers)
    project = ids["project_id"]
    note = client.post(
        "/notes",
        headers=admin_auth_headers,
        json={
            "project_id": project,
            "raw_content": "Follow-up on the figure and its inputs",
            "targets": [
                {"entity_type": "analysis", "entity_id": ids["analysis_id"]},
                {"entity_type": "dataset", "entity_id": ids["dataset_id"]},
                {"entity_type": "note", "entity_id": ids["note_id"]},
                {"entity_type": "session", "entity_id": ids["scientific_session_id"]},
                {"entity_type": "visualization", "entity_id": ids["viz_id"]},
            ],
        },
    )
    assert note.status_code == 201, note.text
    response = client.get(
        f"/projects/{project}/graph", params={"view": "full"}, headers=admin_auth_headers
    )
    assert response.status_code == 200, response.text
    graph = response.json()["data"]
    kinds = {node["id"]: node["entity_type"] for node in graph["nodes"]}
    connections = {
        (edge["relationship"], kinds[edge["source"]], kinds[edge["target"]])
        for edge in graph["edges"]
    }
    expected = {
        (relationship, source, target)
        for relationship, (source, target) in PROJECT_GRAPH_RELATIONSHIP_ENDPOINTS.items()
    }
    assert expected <= connections
    assert {"leads_to"} == PRESENTATION_ONLY_RELATIONSHIPS
