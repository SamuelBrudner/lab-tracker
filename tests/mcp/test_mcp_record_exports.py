"""A tool must return the record and layer that were requested, even after a switch."""

import httpx
import pytest

from tests.support.mcp_project_reads import OTHER_ID, PROJECT_ID
from tests.support.mcp_project_reads import call as call

# A deployment can use a stable public identifier base distinct from the API host.
BASE = "https://records.example/lab"
ROOT = f"{BASE}/goals/{PROJECT_ID}/ara-artifact"


@pytest.mark.parametrize(
    ("kind", "route"), [("dataset", "datasets"), ("analysis", "analyses"), ("claim", "claims")]
)
def test_provenance_does_not_return_a_stale_document(call, kind, route):
    tool = f"lab_tracker_get_{kind}_provenance"
    args = {f"{kind}_id": PROJECT_ID.upper()}
    old = {"@id": f"{BASE}/{route}/{OTHER_ID}", "label": "other result"}
    reply = call(tool, project_id=None, response={"@graph": [old]}, **args)
    assert reply.get("error", {}).get("code") == "invalid_response"
    assert "other result" not in str(reply)
    assert OTHER_ID not in str(reply)
    root = {"@id": f"{BASE}/{route}/{PROJECT_ID}"}
    nodes = [{"@id": "https://records.example/lab/agents/owner"}, root]
    result = call(tool, project_id=None, response={"@graph": nodes}, **args)
    assert result["@graph"] == nodes


@pytest.mark.parametrize("fault", ["scope", "wrong-layer", "nested-layer", "partial", "redirect"])
def test_a_goal_export_cannot_mix_records_or_layers(call, fault):
    tool = "lab_tracker_export_goal_artifact"
    args = {"project_id": None, "goal_id": PROJECT_ID}
    layer = {
        "@id": ROOT + "/logic",
        "layer": "logic",
        "scope": {"entityId": PROJECT_ID},
        "@graph": [],
    }
    if fault == "nested-layer":
        document = {
            "@id": ROOT,
            "layers": {"logic": {**layer, "@id": ROOT.replace(PROJECT_ID, OTHER_ID) + "/logic"}},
        }
    else:
        args["layer"] = "logic"
        document = dict(layer)
        if fault == "scope":
            document["scope"] = {"entityId": OTHER_ID}
        elif fault == "wrong-layer":
            document.update({"@id": ROOT + "/trace", "layer": "trace"})
    document["label"] = "wrong export"
    status = {"partial": 206, "redirect": 307}.get(fault, 200)
    failed = call(tool, **args, response=lambda request: httpx.Response(status, json=document))
    assert failed.get("error", {}).get("code") == "invalid_response"
    assert "wrong export" not in str(failed)
    assert OTHER_ID not in str(failed)
    expected = layer if "layer" in args else {"@id": ROOT, "layers": {"logic": layer}}
    retried = call(tool, **args, response=expected)
    assert retried["@id"] == expected["@id"]
