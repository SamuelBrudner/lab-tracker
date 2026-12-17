from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from lab_tracker import mcp_server
from lab_tracker.auth import utc_now
from lab_tracker.mcp_tools import read
from tests.support.accounts import register_test_user
from tests.support.mcp import (
    GOAL_ID,
    PROJECT_ID,
    VIZ_ID,
    _json_response,
    mcp_client,
)
from tests.support.project_graph import two_results

DATASET_ID = "22222222-2222-4222-8222-222222222222"
ANALYSIS_ID = "33333333-3333-4333-8333-333333333333"
CLAIM_ID = "44444444-4444-4444-8444-444444444444"
QUESTION_ID = "66666666-6666-4666-8666-666666666666"
SESSION_ID = "88888888-8888-4888-8888-888888888888"


@pytest.fixture
def reader(client, admin_auth_headers, monkeypatch):
    client.headers.update(admin_auth_headers)
    monkeypatch.setattr(read, "client_from_env", lambda: mcp_client(client, admin_auth_headers))
    try:
        yield client
    finally:
        read.close_cached_read_client()


def test_read_tools_follow_the_selected_chain_of_evidence(reader, admin_auth_headers):
    project, east, west = two_results(reader, admin_auth_headers)
    for side in (east, west):
        analysis = read.lab_tracker_list_analyses(
            project_id=project, question_id=side["question_id"]
        )
        assert [row["analysis_id"] for row in analysis["data"]] == [side["analysis_id"]]
        claims = read.lab_tracker_list_claims(project_id=project, dataset_id=side["dataset_id"])
        assert [row["claim_id"] for row in claims["data"]] == [side["claim_id"]]
        figures = read.lab_tracker_list_visualizations(
            project_id=project, analysis_id=side["analysis_id"]
        )
        assert [row["viz_id"] for row in figures["data"]] == [side["viz_id"]]


def test_session_and_goal_types_select_different_records(reader):
    project = reader.post("/projects", json={"name": "Two kinds"}).json()["data"]["project_id"]
    question = reader.post(
        "/questions",
        json={
            "project_id": project,
            "text": "What changed?",
            "question_type": "descriptive",
            "status": "active",
        },
    ).json()["data"]["question_id"]
    sessions = {}
    for kind, fields in [("operational", {}), ("scientific", {"primary_question_id": question})]:
        sessions[kind] = reader.post(
            "/sessions", json={"project_id": project, "session_type": kind, **fields}
        ).json()["data"]["session_id"]
    for kind, expected in sessions.items():
        response = read.lab_tracker_list_sessions(project_id=project, session_type=kind)
        assert [row["session_id"] for row in response["data"]] == [expected]

    goals = {}
    for kind in ("paper", "talk"):
        goals[kind] = reader.post(
            f"/projects/{project}/goals", json={"title": kind, "goal_type": kind}
        ).json()["data"]["goal_id"]
    for kind, expected in goals.items():
        response = read.lab_tracker_list_goals(project_id=project, goal_type=kind)
        assert [row["goal_id"] for row in response["data"]] == [expected]


def test_assistant_limits_shared_project_notes_to_the_requested_author(reader):
    project = reader.post("/projects", json={"name": "Shared"}).json()["data"]["project_id"]
    other = register_test_user(reader)
    reader.post(
        f"/projects/{project}/members",
        json={
            "user_id": other.user_id,
            "role": "contributor",
        },
    ).raise_for_status()
    reader.post("/notes", json={"project_id": project, "raw_content": "First"}).raise_for_status()
    selected = reader.post(
        "/notes", json={"project_id": project, "raw_content": "Second"}, headers=other.headers
    )
    response = read.lab_tracker_list_notes(project_id=project, created_by=other.user_id)
    assert [row["note_id"] for row in response["data"]] == [selected.json()["data"]["note_id"]]


def test_client_list_questions_sends_hierarchy_filters() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/questions":
            assert request.url.params["project_id"] == "project-1"
            assert request.url.params["parent_question_id"] == "question-root"
            assert request.url.params["ancestor_question_id"] == "question-ancestor"
            return _json_response(200, {"data": [], "meta": {"total": 0}})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.list_questions(
            project_id="project-1",
            parent_question_id="question-root",
            ancestor_question_id="question-ancestor",
        )
    finally:
        client.close()

    assert payload["data"] == []


def test_client_low_level_read_tools_call_retained_routes() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/sessions":
            assert request.url.params["project_id"] == PROJECT_ID
            assert request.url.params["session_type"] == "scientific"
            return _json_response(200, {"data": [{"session_id": SESSION_ID}]})
        if request.url.path == "/datasets":
            assert request.url.params["status"] == "committed"
            return _json_response(200, {"data": [{"dataset_id": DATASET_ID}]})
        if request.url.path == "/analyses":
            assert request.url.params["dataset_id"] == DATASET_ID
            return _json_response(200, {"data": [{"analysis_id": ANALYSIS_ID}]})
        if request.url.path == "/claims":
            assert request.url.params["analysis_id"] == ANALYSIS_ID
            return _json_response(200, {"data": [{"claim_id": CLAIM_ID}]})
        if request.url.path == "/visualizations":
            assert request.url.params["claim_id"] == CLAIM_ID
            return _json_response(200, {"data": [{"viz_id": VIZ_ID}]})
        if request.url.path == f"/datasets/{DATASET_ID}/provenance":
            return _json_response(200, {"data": {"@id": DATASET_ID}})
        if request.url.path == f"/analyses/{ANALYSIS_ID}/provenance":
            return _json_response(200, {"data": {"@id": ANALYSIS_ID}})
        if request.url.path == f"/claims/{CLAIM_ID}/provenance":
            return _json_response(200, {"data": {"@id": CLAIM_ID}})
        if request.url.path == f"/goals/{GOAL_ID}":
            return _json_response(200, {"data": {"goal_id": GOAL_ID}})
        if request.url.path == f"/goals/{GOAL_ID}/ara-artifact/src":
            return _json_response(200, {"data": {"@id": "goal-src"}})
        if request.url.path == f"/questions/{QUESTION_ID}/ara-artifact":
            return _json_response(200, {"data": {"@id": "question-artifact"}})
        if request.url.path == f"/projects/{PROJECT_ID}/publication-readiness":
            return _json_response(
                200,
                {
                    "data": {
                        "project_id": PROJECT_ID,
                        "unsupported_claims": [],
                        "ungrounded_questions": [],
                        "orphaned_entities": [],
                        "broken_external_refs": [],
                        "seal_level": "ara_l1",
                    }
                },
            )
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        assert (
            client.list_sessions(
                project_id=PROJECT_ID,
                session_type="scientific",
            )["data"][0]["session_id"]
            == SESSION_ID
        )
        assert client.list_datasets(status="committed")["data"][0]["dataset_id"] == DATASET_ID
        assert client.list_analyses(dataset_id=DATASET_ID)["data"][0]["analysis_id"] == (
            ANALYSIS_ID
        )
        assert client.list_claims(analysis_id=ANALYSIS_ID)["data"][0]["claim_id"] == CLAIM_ID
        assert client.list_visualizations(claim_id=CLAIM_ID)["data"][0]["viz_id"] == VIZ_ID
        assert client.get_dataset_provenance(DATASET_ID)["data"]["@id"] == DATASET_ID
        assert client.get_analysis_provenance(ANALYSIS_ID)["data"]["@id"] == ANALYSIS_ID
        assert client.get_claim_provenance(CLAIM_ID)["data"]["@id"] == CLAIM_ID
        assert client.get_goal(GOAL_ID)["data"]["goal_id"] == GOAL_ID
        assert client.export_goal_artifact(GOAL_ID, layer="src")["data"]["@id"] == ("goal-src")
        assert client.export_question_subtree(QUESTION_ID)["data"]["@id"] == ("question-artifact")
        assert client.publication_readiness(PROJECT_ID)["data"]["seal_level"] == "ara_l1"
    finally:
        client.close()

    assert [request.url.path for request in requests] == [
        "/sessions",
        "/datasets",
        "/analyses",
        "/claims",
        "/visualizations",
        f"/datasets/{DATASET_ID}/provenance",
        f"/analyses/{ANALYSIS_ID}/provenance",
        f"/claims/{CLAIM_ID}/provenance",
        f"/goals/{GOAL_ID}",
        f"/goals/{GOAL_ID}/ara-artifact/src",
        f"/questions/{QUESTION_ID}/ara-artifact",
        f"/projects/{PROJECT_ID}/publication-readiness",
    ]


def test_client_serializes_json_bearing_association_filters() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/analyses":
            assert request.url.params["project_id"] == "project-1"
            assert request.url.params["dataset_id"] == "dataset-1"
            assert request.url.params["question_id"] == "question-1"
            return _json_response(200, {"data": []})
        if request.url.path == "/notes":
            assert request.url.params["project_id"] == "project-1"
            assert request.url.params["target_entity_type"] == "dataset"
            assert request.url.params["target_entity_id"] == "dataset-1"
            assert request.url.params["evidence_content_hash"] == "sha-1"
            return _json_response(200, {"data": []})
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert client.list_analyses(
            project_id="project-1",
            dataset_id="dataset-1",
            question_id="question-1",
        ) == {"data": []}
        assert client.list_notes(
            project_id="project-1",
            target_entity_type="dataset",
            target_entity_id="dataset-1",
            evidence_content_hash="sha-1",
        ) == {"data": []}
    finally:
        client.close()

    assert [request.url.path for request in requests] == ["/analyses", "/notes"]


def test_list_notes_tool_forwards_evidence_content_hash(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert request.url.path == "/notes"
        assert request.url.params["project_id"] == PROJECT_ID
        assert request.url.params["evidence_content_hash"] == "sha-1"
        return _json_response(200, {"data": []})

    api_client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: api_client)
    try:
        payload = read_tools.lab_tracker_list_notes(
            project_id=PROJECT_ID,
            evidence_content_hash="sha-1",
        )
    finally:
        read_tools.close_cached_read_client()

    assert payload["data"] == []
    assert [request.url.path for request in captured] == ["/notes"]


def test_client_describe_schema_calls_api_discovery_route() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/schema/describe":
            assert request.url.params["entity_type"] == "claim"
            return _json_response(
                200,
                {
                    "data": {
                        "entities": {
                            "claim": {
                                "status": {"allowed_values": ["proposed", "supported", "rejected"]}
                            }
                        }
                    }
                },
            )
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.describe_schema(entity_type="claim")
    finally:
        client.close()

    assert payload["data"]["entities"]["claim"]["status"]["allowed_values"] == [
        "proposed",
        "supported",
        "rejected",
    ]
    assert [request.url.path for request in requests] == ["/schema/describe"]


def test_decision_context_posts_to_api_route() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/assistant/decision-context"
        body = json.loads(request.content.decode("utf-8"))
        assert body == {
            "task_kind": "research_writing",
            "query": "baseline controls",
            "project_id": "project-1",
            "limit": 5,
        }
        return _json_response(
            200,
            {
                "data": {
                    "task_kind": "research_writing",
                    "query": "baseline controls",
                },
                "meta": {"limit": 5},
            },
        )

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )

    try:
        payload = client.get_decision_context(
            task_kind="research_writing",
            query="baseline controls",
            project_id="project-1",
            limit=5,
        )
    finally:
        client.close()

    assert payload["data"]["task_kind"] == "research_writing"
    assert len(requests) == 1


def test_read_only_viewer_lpat_reaches_decision_context_through_mcp_tool(
    client: TestClient,
    scoped_project_member,
    monkeypatch,
) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    issued = client.post(
        "/auth/tokens",
        json={
            "label": "MCP decision context",
            "role": "viewer",
            "read_only": True,
            "scope": "all",
            "expires_at": (utc_now() + timedelta(days=7)).isoformat(),
        },
        headers=scoped_project_member.member_headers,
    )
    assert issued.status_code == 201, issued.text
    issued_token = issued.json()["data"]
    assert issued_token["role"] == "viewer"
    assert issued_token["read_only"] is True
    assert issued_token["scope"] == "all"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        forwarded_headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in {"host", "content-length"}
        }
        response = client.request(
            request.method,
            request.url.path,
            params=list(request.url.params.multi_items()),
            content=request.content,
            headers=forwarded_headers,
        )
        return httpx.Response(
            response.status_code,
            content=response.content,
            headers=response.headers,
            request=request,
        )

    def factory() -> mcp_server.LabTrackerAPIClient:
        return mcp_server.LabTrackerAPIClient(
            mcp_server.MCPSettings(
                base_url="http://testserver",
                api_key=issued_token["secret"],
            ),
            transport=httpx.MockTransport(handler),
        )

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", factory)
    try:
        payload = read_tools.lab_tracker_get_decision_context(
            task_kind="summary",
            query="MCP scoped context",
            project_id=scoped_project_member.visible_project_id,
        )
    finally:
        read_tools.close_cached_read_client()

    assert payload["data"]["scope"]["project"]["project_id"] == (
        scoped_project_member.visible_project_id
    )
    # The packet came back empty, so the tool confirmed with one graph-overview
    # read, under the same read-only token and surface, before suggesting Orient.
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/assistant/decision-context"),
        ("GET", f"/projects/{scoped_project_member.visible_project_id}/graph/overview"),
    ]
    for request in requests:
        assert request.headers["authorization"].startswith("Bearer lpat_")
        assert request.headers["x-labtracker-surface"] == "mcp"
    assert payload["next_action"]["action"] == "suggest_orientation_checkpoint"
    # This caller is a viewer, so the hint must not promise them the button.
    assert "View project orientation" in payload["next_action"]["reason"]
    assert json.loads(requests[0].content) == {
        "task_kind": "summary",
        "query": "MCP scoped context",
        "project_id": scoped_project_member.visible_project_id,
        "limit": 20,
    }


def test_decision_context_returns_unavailable_when_api_read_fails() -> None:
    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: _json_response(503, {"error": {"message": "offline"}})
        ),
    )

    try:
        payload = client.get_decision_context(
            task_kind="research_writing",
            query="baseline",
            project_id="project-1",
        )
    finally:
        client.close()

    assert payload["error"]["code"] == "lab_tracker_unavailable"
    assert payload["error"]["message"].startswith("Lab Tracker unavailable")
    assert payload["next_action"]["action"] == "proceed_without_graph_context"
    assert "offline" in payload["error"]["detail"]


def test_decision_context_preserves_validation_error_details() -> None:
    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(
            lambda request: _json_response(
                422,
                {
                    "error": {
                        "code": "request_validation_error",
                        "message": "Request validation failed.",
                        "issues": [{"field": "limit", "message": "Input should be <= 50"}],
                    }
                },
            )
        ),
    )

    try:
        with pytest.raises(mcp_server.LabTrackerAPIValidationError) as exc_info:
            client.get_decision_context(
                task_kind="research_writing",
                query="baseline",
                project_id="project-1",
            )
    finally:
        client.close()

    exc = exc_info.value
    assert exc.status_code == 422
    assert exc.code == "request_validation_error"
    assert exc.issues == [{"field": "limit", "message": "Input should be <= 50"}]
    assert "limit: Input should be <= 50" in str(exc)


def test_read_tool_returns_unavailable_contract_when_api_is_down(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    class BrokenClient:
        def list_projects(self, **_kwargs):
            raise mcp_server.LabTrackerAPIUnavailableError("HTTP 502 bad gateway")

        def close(self) -> None:
            return None

    monkeypatch.setattr(read_tools, "client_from_env", lambda: BrokenClient())

    payload = read_tools.lab_tracker_list_projects()

    assert payload["error"]["code"] == "lab_tracker_unavailable"
    assert payload["error"]["operation"] == "lab_tracker_list_projects"
    assert payload["data"] is None
    assert payload["next_action"]["action"] == "proceed_without_graph_context"


def test_read_tool_returns_structured_api_errors(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    class InvalidClient:
        def get_decision_context(self, **_kwargs):
            raise mcp_server.LabTrackerAPIValidationError(
                "Request validation failed. Issues: limit: Input should be <= 50.",
                status_code=422,
                code="request_validation_error",
                issues=[{"field": "limit", "message": "Input should be <= 50"}],
            )

        def close(self) -> None:
            return None

    monkeypatch.setattr(read_tools, "client_from_env", lambda: InvalidClient())

    payload = read_tools.lab_tracker_get_decision_context(
        task_kind="research_writing",
        query="baseline",
        limit=100,
    )

    assert payload["error"]["code"] == "request_validation_error"
    assert payload["error"]["status_code"] == 422
    assert payload["error"]["issues"] == [{"field": "limit", "message": "Input should be <= 50"}]
    assert payload["next_action"]["action"] == "revise_request_or_credentials"
    read_tools.close_cached_read_client()


def test_read_tools_reuse_cached_client(monkeypatch) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    class FakeClient:
        def __init__(self) -> None:
            self.close_count = 0

        def list_projects(self, **_kwargs):
            return {"data": [{"project_id": "project-1"}]}

        def list_goals(self, **_kwargs):
            return {"data": [{"goal_id": "goal-1"}]}

        def close(self) -> None:
            self.close_count += 1

    clients: list[FakeClient] = []

    def factory() -> FakeClient:
        client = FakeClient()
        clients.append(client)
        return client

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", factory)

    try:
        assert read_tools.lab_tracker_list_projects()["data"][0]["project_id"] == "project-1"
        assert read_tools.lab_tracker_list_goals()["data"][0]["goal_id"] == "goal-1"
        assert len(clients) == 1
        assert clients[0].close_count == 0
    finally:
        read_tools.close_cached_read_client()

    assert clients[0].close_count == 1


def test_next_questions_ranks_goal_linked_active_questions(
    client: TestClient, admin_auth_headers: dict[str, str], monkeypatch
) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    def create(path, **fields):
        response = client.post(path, json=fields, headers=admin_auth_headers)
        assert response.status_code == 201, response.text
        return response.json()["data"]

    project = create("/projects", name="Ranked work")["project_id"]
    goal = create(f"/projects/{project}/goals", title="Paper", goal_type="paper")["goal_id"]
    unlinked, linked = [
        create(
            "/questions",
            project_id=project,
            text=text,
            question_type="descriptive",
            status="active",
        )["question_id"]
        for text in ("A first question?", "Which control supports the claim?")
    ]
    create(f"/goals/{goal}/links", entity_type="question", entity_id=linked, relation="addresses")

    settings = mcp_server.MCPSettings(
        base_url="http://testserver", api_key=admin_auth_headers["Authorization"].split()[1]
    )
    monkeypatch.setattr(
        read_tools,
        "client_from_env",
        lambda: mcp_server.LabTrackerAPIClient(settings, transport=client._transport),
    )
    try:
        payload = read_tools.lab_tracker_next_questions(limit=2)
        top, other = payload["data"]
        assert [top["question"]["question_id"], other["question"]["question_id"]] == [
            linked,
            unlinked,
        ]
        assert top["score"] > other["score"]
        action = payload["next_action"]
        assert action["tool"] == "lab_tracker_get_decision_context"
        context = read_tools.lab_tracker_get_decision_context(**action["arguments"])["data"]
    finally:
        read_tools.close_cached_read_client()

    assert context["scope"]["project"]["project_id"] == project
    assert [anchor["entity_id"] for anchor in context["scope"]["anchors"]] == [linked]
    assert context["questions"][0]["question_id"] == linked
