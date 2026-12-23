from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from lab_tracker import mcp_server
from tests.support.mcp import (
    GOAL_ID,
    _json_response,
    call_tool,
    in_process_mcp,
)
from tests.support.project_graph import create_project, two_results
from tests.support.visualizations import create_visualization_context


def test_write_tool_returns_structured_api_errors(monkeypatch) -> None:
    from lab_tracker.mcp_tools import write as write_tools

    class InvalidClient:
        def create_note(self, **_kwargs):
            raise mcp_server.LabTrackerAPIValidationError(
                "Request validation failed. Issues: raw_content: Required.",
                status_code=422,
                code="request_validation_error",
                issues=[{"field": "raw_content", "message": "Required"}],
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(write_tools, "client_from_env", lambda: InvalidClient())

    payload = write_tools.lab_tracker_create_note(
        project_id="project-1",
        raw_content="",
    )

    assert payload["error"]["code"] == "request_validation_error"
    assert payload["error"]["status_code"] == 422
    assert payload["error"]["issues"] == [{"field": "raw_content", "message": "Required"}]
    assert payload["data"] is None
    assert payload["next_action"]["action"] == "revise_request_or_credentials"


def test_write_tool_returns_unavailable_contract_when_api_is_down(monkeypatch) -> None:
    from lab_tracker.mcp_tools import write as write_tools

    class BrokenClient:
        def create_project(self, **_kwargs):
            raise mcp_server.LabTrackerAPIUnavailableError("HTTP 503 offline")

        def close(self) -> None:
            return None

    monkeypatch.setattr(write_tools, "client_from_env", lambda: BrokenClient())

    payload = write_tools.lab_tracker_create_project(name="Unavailable")

    assert payload["error"]["code"] == "lab_tracker_unavailable"
    assert payload["error"]["operation"] == "lab_tracker_create_project"
    assert payload["data"] is None
    assert payload["next_action"]["action"] == "proceed_without_graph_context"


def test_create_project_uses_api_validation_path() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/auth/login":
            return _json_response(200, {"data": {"access_token": "token-1"}})
        if request.url.path == "/projects":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"name": "Neuron Map", "description": "demo"}
            assert request.headers["authorization"] == "Bearer token-1"
            return _json_response(201, {"data": {"name": "Neuron Map"}})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="mcp-user",
            password="mcp-pass",
        ),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.create_project(name="Neuron Map", description="demo")
    finally:
        client.close()

    assert payload == {"data": {"name": "Neuron Map"}}
    assert [request.url.path for request in requests] == ["/auth/login", "/projects"]


def test_create_note_rejects_invalid_status_before_api_request() -> None:
    requests: list[httpx.Request] = []

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: (
                requests.append(request)
                or _json_response(500, {"error": {"message": "unexpected request"}})
            )
        ),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIError, match="Allowed note statuses"):
            client.create_note(
                project_id="project-1",
                raw_content="capture",
                status="active",
            )
    finally:
        client.close()

    assert requests == []


@pytest.fixture
def evidence(client, admin_auth_headers):
    client.headers.update(admin_auth_headers)
    return two_results(client, admin_auth_headers)


def _saved(client, response, path, id_key):
    assert response.get("data"), response
    saved = client.get(f"/{path}/{response['data'][id_key]}")
    assert saved.status_code == 200, saved.text
    return saved.json()["data"]


@pytest.mark.feature_reads
def test_note_keeps_its_targets_and_scalar_metadata(client, evidence, ask):
    project, east, west = evidence
    targets = [
        {"entity_type": "claim", "entity_id": east["claim_id"]},
        {"entity_type": "visualization", "entity_id": west["viz_id"]},
    ]
    result = ask(
        "lab_tracker_create_note",
        project_id=project,
        raw_content="Capture",
        origin="ai_executed",
        transcribed_text="Incubate at ten degrees",
        status="STAGED",
        targets=targets,
        metadata={"source": "mcp", "trial": 7, "verified": True, "score": 1.5, "rack": "007"},
    )
    note = _saved(client, result, "notes", "note_id")
    assert note["origin"] == "ai_executed"
    assert note["status"] == "staged"
    assert note["raw_content"] == "Capture"
    assert note["transcribed_text"] == "Incubate at ten degrees"
    assert sorted(note["targets"], key=lambda target: target["entity_type"]) == targets
    assert note["metadata"]["rack"] == "007"
    assert note["metadata"]["source"] == "mcp"
    assert int(note["metadata"]["trial"]) == 7
    assert float(note["metadata"]["score"]) == 1.5
    assert str(note["metadata"]["verified"]).lower() == "true"


@pytest.mark.feature_reads
def test_new_question_and_dataset_keep_their_distinct_question_links(
    client, evidence, ask, admin_auth_headers
):
    project, east, west = evidence
    parents = [east["question_id"], west["question_id"]]
    result = ask(
        "lab_tracker_create_question",
        project_id=project,
        text="What do the results share?",
        question_type="hypothesis_driven",
        hypothesis="They share a temperature response.",
        parent_question_ids=parents,
        origin="user",
        status="active",
    )
    child = _saved(client, result, "questions", "question_id")
    assert child["origin"] == "user"
    assert child["text"] == "What do the results share?"
    assert child["hypothesis"] == "They share a temperature response."
    assert sorted(child["parent_question_ids"]) == sorted(parents)

    fields = dict(
        project_id=project,
        primary_question_id=child["question_id"],
        secondary_question_ids=parents,
        status="STAGED",
        origin="ai_executed",
        commit_manifest={"metadata": {"source": "paper"}},
    )
    rejected = call_tool(
        client, admin_auth_headers, "lab_tracker_create_dataset", **fields, commit_hash="wrong"
    )
    assert "commit_hash" in rejected["error"]["message"]
    result = ask("lab_tracker_create_dataset", **fields)
    assert result["next_action"]["tool"] == "lab_tracker_create_analysis"
    dataset = _saved(client, result, "datasets", "dataset_id")
    assert dataset["origin"] == "ai_executed"
    assert dataset["commit_manifest"]["metadata"]["source"] == "paper"
    assert dataset["commit_hash"]
    assert dataset["status"] == "staged"
    assert sorted((q["question_id"], q["role"]) for q in dataset["question_links"]) == sorted(
        [(child["question_id"], "primary"), *((key, "secondary") for key in parents)]
    )


@pytest.mark.feature_reads
def test_analysis_and_figure_keep_both_links(client, evidence, ask):
    project, east, west = evidence
    datasets = [east["dataset_id"], west["dataset_id"]]
    result = ask(
        "lab_tracker_create_analysis",
        project_id=project,
        dataset_ids=datasets,
        method_hash="publication:method",
        code_version="v1",
        environment_hash="env-1",
        origin="ai_executed",
    )
    analysis = _saved(client, result, "analyses", "analysis_id")
    assert analysis["origin"] == "ai_executed"
    assert sorted(analysis["dataset_ids"]) == sorted(datasets)
    assert analysis["environment_hash"] == "env-1"
    assert analysis["method_hash"] == "publication:method"
    assert analysis["code_version"] == "v1"

    claims = [east["claim_id"], west["claim_id"]]
    result = ask(
        "lab_tracker_create_visualization",
        analysis_id=east["analysis_id"],
        viz_type="figure",
        file_path="plot.png",
        caption="Both results",
        related_claim_ids=claims,
        origin="ai_executed",
    )
    figure = _saved(client, result, "visualizations", "viz_id")
    assert figure["origin"] == "ai_executed"
    assert figure["analysis_id"] == east["analysis_id"]
    assert figure["caption"] == "Both results"
    assert figure["file_path"] == "plot.png"
    assert sorted(figure["related_claim_ids"]) == sorted(claims)


@pytest.mark.feature_reads
def test_claim_support_and_the_direction_of_a_claim_link(client, evidence, ask):
    project, east, west = evidence
    analyses = [east["analysis_id"], west["analysis_id"]]
    result = ask(
        "lab_tracker_create_claim",
        project_id=project,
        statement="Combined effect",
        verification_plan="Repeat in a fresh cohort",
        refuting_outcome="No effect in either group",
        falsification_criteria="Both estimates below threshold",
        confidence=82.5,
        status="SUPPORTED",
        supported_by_analysis_ids=analyses,
        answers_question_ids=[east["question_id"]],
        supported_by_dataset_ids=[west["dataset_id"]],
        origin="ai_executed",
    )
    claim = _saved(client, result, "claims", "claim_id")
    assert claim["origin"] == "ai_executed"
    assert claim["answers_question_ids"] == [east["question_id"]]
    assert claim["supported_by_dataset_ids"] == [west["dataset_id"]]
    assert claim["status"] == "supported"
    assert claim["confidence"] == 82.5
    assert claim["verification_plan"] == "Repeat in a fresh cohort"
    assert claim["refuting_outcome"] == "No effect in either group"
    assert claim["falsification_criteria"] == "Both estimates below threshold"
    assert sorted(claim["supported_by_analysis_ids"]) == sorted(analyses)
    result = ask(
        "lab_tracker_create_claim",
        project_id=project,
        statement="Interpretation only",
        confidence=55,
    )
    extension = _saved(client, result, "claims", "claim_id")
    assert extension["origin"] == "user"
    assert extension["status"] == "proposed"

    source, target = extension["claim_id"], claim["claim_id"]
    ask(
        "lab_tracker_create_claim_edge", claim_id=source, target_claim_id=target, relation="extends"
    )
    (link,) = client.get(f"/claims/{source}/edges").json()["data"]
    assert (link["claim_id"], link["target_claim_id"], link["relation"]) == (
        source,
        target,
        "extends",
    )
    assert client.get(f"/claims/{target}/edges").json()["data"] == []


@pytest.mark.feature_reads
def test_goal_keeps_its_reference_and_slots_until_explicitly_changed(client, evidence, ask):
    project, east, _ = evidence
    reference = "https://example.invalid/plan"
    created = ask(
        "lab_tracker_create_goal",
        project_id=project,
        goal_type="paper",
        title="Original",
        origin="ai_executed",
        attributes={"target_venue": "Journal of Methods"},
        target_date="2030-04-01",
        external_ref=reference,
    )
    goal_id = created["data"]["goal_id"]
    url = "/goals/" + goal_id
    assert client.get(url).json()["data"]["attributes"] == {"target_venue": "Journal of Methods"}
    for slot in ["Table 1", "Table 2"]:
        result = ask(
            "lab_tracker_link_node_to_goal",
            goal_id=goal_id,
            entity_type="claim",
            entity_id=east["claim_id"],
            relation="supporting_evidence",
            slot=slot,
        )
        assert result.get("data"), result
    ask("lab_tracker_update_goal", goal_id=goal_id, title="Renamed")
    saved = client.get(url).json()["data"]
    assert saved["origin"] == "ai_executed"
    assert saved["title"] == "Renamed"
    assert saved["attributes"] == {"target_venue": "Journal of Methods"}
    assert saved["target_date"] == "2030-04-01"
    assert saved["external_ref"] == reference
    assert sorted(link["slot"] for link in saved["links"]) == ["Table 1", "Table 2"]

    ask("lab_tracker_update_goal", goal_id=goal_id, clear_target_date=True, clear_external_ref=True)
    cleared = client.get(url).json()["data"]
    assert cleared["external_ref"] is None
    assert cleared["target_date"] is None
    assert cleared["title"] == "Renamed"
    assert {link["link_id"]: link["slot"] for link in cleared["links"]} == {
        link["link_id"]: link["slot"] for link in saved["links"]
    }


@pytest.mark.parametrize("decision", ["committed", "dropped"])
@pytest.mark.feature_reads
def test_repeating_a_goal_link_keeps_the_reviewers_decision(client, evidence, ask, decision):
    project, east, _ = evidence
    goal = ask("lab_tracker_create_goal", project_id=project, goal_type="talk", title="Results")
    goal_id = goal["data"]["goal_id"]
    url = "/goals/" + goal_id
    link = dict(
        goal_id=goal_id, entity_type="question", entity_id=east["question_id"], relation="addresses"
    )
    initial = ask("lab_tracker_link_node_to_goal", **link)["data"]
    assert initial["link_status"] == "candidate"
    client.patch(
        url + "/links/" + initial["link_id"], json={"link_status": decision}
    ).raise_for_status()

    replay = ask("lab_tracker_link_node_to_goal", **link)
    assert replay["data"]["link_status"] == decision
    (saved,) = client.get(url).json()["data"]["links"]
    assert saved["link_id"] == initial["link_id"]
    assert saved["link_status"] == decision

    ask("lab_tracker_link_node_to_goal", **link, link_status="candidate")
    (changed,) = client.get(url).json()["data"]["links"]
    assert changed["link_status"] == "candidate"


def test_client_update_goal_retries_401_without_dropping_explicit_nulls(
    monkeypatch,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _json_response(401, {"error": {"message": "expired"}})
        return _json_response(200, {"data": {"goal_id": GOAL_ID}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(client, "initial_bearer", lambda: "expired-token")
    monkeypatch.setattr(client, "refresh_bearer", lambda _response: "refreshed-token")

    try:
        client.update_goal(goal_id=GOAL_ID, clear_target_date=True)
    finally:
        client.close()

    assert [json.loads(request.content) for request in requests] == [
        {"target_date": None},
        {"target_date": None},
    ]
    assert [request.headers["authorization"] for request in requests] == [
        "Bearer expired-token",
        "Bearer refreshed-token",
    ]


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"target_date": "2026-12-01", "clear_target_date": True}, "target_date"),
        ({"external_ref": "doi:10.1234/example", "clear_external_ref": True}, "external_ref"),
    ],
)
def test_client_update_goal_rejects_value_and_clear_conflicts(
    kwargs: dict[str, object],
    field: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("conflicting update must fail before an HTTP request")

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIValidationError) as exc_info:
            client.update_goal(goal_id=GOAL_ID, **kwargs)
    finally:
        client.close()

    assert exc_info.value.code == "validation_error"
    assert field in str(exc_info.value)


@pytest.mark.feature_reads
def test_visualization_upload_survives_download_and_retry(tmp_path, client, admin_auth_headers):
    viz_id = create_visualization_context(client, admin_auth_headers)["viz_id"]
    path = tmp_path / "figure.png"
    image = b"\x89PNG\r\n\x1a\n\x00figure-contents\xff"
    path.write_bytes(image)
    checksum = hashlib.sha256(image).hexdigest()
    with in_process_mcp(client, admin_auth_headers) as mcp:

        def upload():
            return mcp.upload_visualization_file(
                viz_id=viz_id,
                file_path=str(path),
                checksum_sha256=checksum,
                size_bytes=len(image),
                expected_current_storage_id="absent",
            )

        first = upload()
        retry = upload()

    assert first["meta"]["asset_outcome"] == "created"
    assert retry["meta"]["asset_outcome"] == "reused"
    url = f"/visualizations/{viz_id}"
    asset = client.get(url, headers=admin_auth_headers).json()["data"]["asset"]
    assert asset["storage_id"]
    assert asset == first["data"]["asset"] == retry["data"]["asset"]
    assert asset["filename"] == path.name
    assert asset["checksum"] == checksum
    assert asset["size_bytes"] == len(image)
    download = client.get(f"{url}/file/download", headers=admin_auth_headers)
    assert download.status_code == 200
    assert download.content == image


@pytest.mark.parametrize(
    ("method_name", "kwargs", "message"),
    [
        (
            "create_dataset",
            {
                "project_id": "project-1",
                "primary_question_id": "question-1",
                "status": "active",
            },
            "Allowed dataset statuses",
        ),
        (
            "create_analysis",
            {
                "project_id": "project-1",
                "dataset_ids": ["dataset-1"],
                "method_hash": "method-1",
                "code_version": "v1",
                "status": "active",
            },
            "Allowed analysis statuses",
        ),
        (
            "create_claim",
            {
                "project_id": "project-1",
                "statement": "claim",
                "confidence": 50.0,
                "status": "archived",
            },
            "Allowed claim statuses",
        ),
    ],
)
def test_create_evidence_tools_reject_invalid_status_before_api_request(
    method_name: str,
    kwargs: dict[str, object],
    message: str,
) -> None:
    requests: list[httpx.Request] = []
    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: (
                requests.append(request)
                or _json_response(500, {"error": {"message": "unexpected request"}})
            )
        ),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIError, match=message):
            getattr(client, method_name)(**kwargs)
    finally:
        client.close()

    assert requests == []


def test_create_note_rejects_nested_metadata_before_api_request() -> None:
    requests: list[httpx.Request] = []

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: (
                requests.append(request)
                or _json_response(500, {"error": {"message": "unexpected request"}})
            )
        ),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIError, match="metadata values"):
            client.create_note(
                project_id="project-1",
                raw_content="capture",
                metadata={"nested": {"source": "mcp"}},
            )
    finally:
        client.close()

    assert requests == []


@pytest.mark.feature_reads
def test_direct_note_cannot_claim_review_without_a_draft(client, admin_auth_headers, ask):
    project = create_project(client, admin_auth_headers)
    result = call_tool(
        client,
        admin_auth_headers,
        "lab_tracker_create_note",
        project_id=project,
        raw_content="Not reviewed",
        origin="ai_suggested",
    )
    assert "Allowed origin" in result["error"]["message"]
    assert ask("lab_tracker_list_notes", project_id=project)["data"] == []
