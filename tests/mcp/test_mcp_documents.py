"""Read linked records, provenance graphs and individual artifact layers through MCP."""

import pytest

from tests.support.mcp import call_data_tool, call_tool
from tests.support.project_graph import create_evidence_graph

pytestmark = pytest.mark.feature_reads


@pytest.fixture
def records(client, admin_auth_headers):
    return create_evidence_graph(client, admin_auth_headers)


@pytest.mark.parametrize(
    "kind,collection,creator",
    [
        ("dataset", "datasets", "wasAttributedTo"),
        ("analysis", "analyses", "wasAssociatedWith"),
        ("claim", "claims", "wasAttributedTo"),
    ],
)
def test_provenance_follows_the_requested_record(
    client, admin_auth_headers, records, kind, collection, creator
):
    owner = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]
    key = f"{kind}_id"
    root = f"http://testserver/{collection}/{records[key]}"
    document = call_tool(
        client, admin_auth_headers, f"lab_tracker_get_{kind}_provenance", **{key: records[key]}
    )
    nodes = {row["@id"]: row for row in document["@graph"]}
    record = nodes[root]
    agent = f"http://testserver/agents/{owner}"
    assert record[creator] == {"@id": agent}
    assert nodes[agent]["userId"] == owner
    dataset = {"@id": f"http://testserver/datasets/{records['dataset_id']}"}
    if kind == "dataset":
        commit = nodes[record["wasGeneratedBy"]["@id"]]
        assert commit["sourceSession"] == {
            "@id": f"http://testserver/sessions/{records['source_session_id']}"
        }
    elif kind == "analysis":
        assert record["used"] == [dataset]
    else:
        assert record["supportsDataset"] == [dataset]
        assert record["supportsAnalysis"] == [
            {"@id": f"http://testserver/analyses/{records['analysis_id']}"}
        ]


@pytest.mark.parametrize(
    "tool,key,anchor,layer,member",
    [
        (
            "lab_tracker_export_question_subtree",
            "question_id",
            "replacement_question_id",
            "evidence",
            "datasets/{dataset_id}",
        ),
        ("lab_tracker_export_goal_artifact", "goal_id", "goal_id", "src", "analyses/{analysis_id}"),
    ],
)
def test_export_one_layer_of_the_same_artifact(
    client, admin_auth_headers, records, tool, key, anchor, layer, member
):
    args = {key: records[anchor]}
    full = call_tool(client, admin_auth_headers, tool, **args)
    assert set(full["layers"]) == {"logic", "trace", "evidence", "src"}
    selected = call_tool(client, admin_auth_headers, tool, layer=layer, **args)
    assert "layers" not in selected
    assert selected["@id"] == full["layers"][layer]["@id"]
    nodes = {row["@id"]: row for row in selected["@graph"]}
    assert "http://testserver/" + member.format(**records) in nodes
    assert nodes == {row["@id"]: row for row in full["layers"][layer]["@graph"]}


def test_read_goal_and_its_project_readiness(client, admin_auth_headers, records):
    goal = call_data_tool(
        client, admin_auth_headers, "lab_tracker_get_goal", goal_id=records["goal_id"]
    )["data"]
    assert goal["goal_id"] == records["goal_id"]
    assert goal["title"] == "Graph paper"
    report = call_data_tool(
        client,
        admin_auth_headers,
        "lab_tracker_publication_readiness",
        project_id=records["project_id"],
    )["data"]
    assert report["project_id"] == records["project_id"]
    [gap] = report["unsupported_claims"]
    assert gap["claim_id"] == records["claim_id"]
    assert "falsification criteria" in gap["reason"]
