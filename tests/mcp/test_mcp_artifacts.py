from __future__ import annotations

import base64
import hashlib
import json

import httpx
import pytest

from lab_tracker import mcp_server
from lab_tracker.artifact_resolution_limits import (
    MAX_ARTIFACT_BYTE_OFFSET,
    MAX_INLINE_ARTIFACT_BYTES,
)
from lab_tracker.mcp_tools import READ_TOOLS, WRITE_TOOLS
from tests.support.mcp import (
    _json_response,
)
from tests.support.mcp_project_reads import OTHER_ID, PROJECT_ID
from tests.support.mcp_project_reads import call as call

TOOL = "lab_tracker_resolve_artifact"
CONTENT = b"verified"
HASH = "sha256:" + hashlib.sha256(CONTENT).hexdigest()


def verified_view(content=CONTENT):
    return {
        "status": "verified",
        "entity_type": "dataset",
        "entity_id": PROJECT_ID,
        "artifact_index": 2,
        "expected_hash": HASH,
        "observed_hash": HASH,
        "size_bytes": len(CONTENT),
        "truncated": content != CONTENT,
        "content_base64": base64.b64encode(content).decode(),
        "returned_bytes": len(content),
    }


OTHER_CONTENT = base64.b64encode(b"conflict").decode()
OTHER_HASH = "sha256:" + hashlib.sha256(b"conflict").hexdigest()


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"entity_id": OTHER_ID}, id="record"),
        pytest.param({"entity_type": "analysis"}, id="kind"),
        pytest.param({"artifact_index": 1}, id="index"),
        pytest.param({"artifact_index": None}, id="missing-index"),
        pytest.param(
            {
                "expected_hash": OTHER_HASH,
                "observed_hash": OTHER_HASH,
                "content_base64": OTHER_CONTENT,
            },
            id="wrong-reference",
        ),
        pytest.param({"observed_hash": OTHER_HASH}, id="hash"),
        pytest.param({"content_base64": OTHER_CONTENT}, id="changed-bytes"),
        pytest.param({"content_base64": "!mVyaWZpZWQ="}, id="bad-encoding"),
        pytest.param({"returned_bytes": 7}, id="count"),
        pytest.param({"content_base64": None}, id="missing-content"),
        pytest.param(verified_view(CONTENT[:-1]), id="short"),
        pytest.param({"size_bytes": -1}, id="size"),
        pytest.param({"truncated": True}, id="truncation"),
        pytest.param({"error": {"code": "not_found"}}, id="error"),
        pytest.param(206, id="partial"),
        pytest.param(202, id="pending"),
        pytest.param(307, id="redirect"),
    ],
)
def test_agent_can_retry_a_misdirected_or_damaged_artifact_read(call, reply):
    options = dict(
        project_id=None,
        entity_type="dataset",
        entity_id=PROJECT_ID.upper(),
        artifact_index=2,
        content_hash=HASH,
    )

    def respond(request):
        data = verified_view()
        if isinstance(reply, int):
            return httpx.Response(reply, json={"data": data})
        if "error" in reply:
            return httpx.Response(200, json={"data": data, **reply})
        return httpx.Response(200, json={"data": {**data, **reply}})

    failed = call(TOOL, response=respond, **options)
    assert failed.get("error", {}).get("code") == "invalid_response"
    assert failed["data"] is None
    assert "content_base64" not in str(failed)
    assert OTHER_ID not in str(failed)
    recovered = call(TOOL, response={"data": verified_view()}, **options)
    assert base64.b64decode(recovered["data"]["content_base64"]) == CONTENT
    assert recovered["next_action"]["tool"] == "lab_tracker_get_claim_provenance"


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        ({"max_bytes": 2}, b"ve"),
        ({"byte_start": 1, "byte_end": 4}, b"eri"),
        ({"byte_start": 3, "byte_end": 7, "max_bytes": 1}, b"i"),
        ({"byte_start": 5, "byte_end": 5}, b""),
        ({"byte_start": 9, "byte_end": 10}, b""),
    ],
    ids=["cap", "range", "capped-range", "empty-range", "past-end"],
)
def test_only_the_requested_artifact_view_reaches_the_agent(call, selection, expected):
    options = dict(
        project_id=None, entity_type="dataset", entity_id=PROJECT_ID, artifact_index=2, **selection
    )
    failed = call(TOOL, response={"data": verified_view()}, **options)
    assert failed.get("error", {}).get("code") == "invalid_response"
    assert "content_base64" not in str(failed)
    recovered = call(TOOL, response={"data": verified_view(expected)}, **options)["data"]
    assert recovered["status"] == "verified"
    assert base64.b64decode(recovered["content_base64"]) == expected
    assert recovered["returned_bytes"] == len(expected)
    assert recovered["truncated"] is True


def test_client_resolve_artifact_posts_to_resolve_route() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/external-artifacts/resolve":
            body = json.loads(request.content)
            assert body["entity_type"] == "dataset"
            assert body["entity_id"] == PROJECT_ID
            assert body["artifact_index"] == 2
            assert body["max_bytes"] == 1024
            return _json_response(
                200,
                {"data": verified_view()},
            )
        return _json_response(404, {"error": {"message": "not found"}})

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = client.resolve_external_artifact(
            entity_type="dataset",
            entity_id=PROJECT_ID,
            artifact_index=2,
            max_bytes=1024,
        )
    finally:
        client.close()

    assert result["data"]["status"] == "verified"
    assert result["data"]["content_base64"] == "dmVyaWZpZWQ="
    assert result["data"]["returned_bytes"] == 8
    assert [request.url.path for request in captured] == ["/external-artifacts/resolve"]
    # Optional fields left unset are omitted, so extra="forbid" on the route is safe.
    body = json.loads(captured[0].content)
    assert "content_hash" not in body
    assert "byte_start" not in body


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"max_bytes": True},
        {"max_bytes": False},
        {"max_bytes": 1.0},
        {"max_bytes": "1"},
        {"max_bytes": 0},
        {"max_bytes": -1},
        {"max_bytes": MAX_INLINE_ARTIFACT_BYTES + 1},
        {"byte_start": True, "byte_end": 1},
        {"byte_start": 1.0, "byte_end": 2},
        {"byte_start": "1", "byte_end": 2},
        {"byte_start": -1, "byte_end": 2},
        {
            "byte_start": MAX_ARTIFACT_BYTE_OFFSET + 1,
            "byte_end": MAX_ARTIFACT_BYTE_OFFSET + 1,
        },
        {"byte_start": 0, "byte_end": MAX_ARTIFACT_BYTE_OFFSET + 1},
        {"byte_start": 1},
        {"byte_end": 1},
        {"byte_start": 2, "byte_end": 1},
    ],
)
def test_client_rejects_invalid_artifact_bounds_before_api_request(
    invalid_fields,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("invalid artifact bounds reached the network")

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(mcp_server.LabTrackerAPIValidationError) as exc_info:
            client.resolve_external_artifact(
                entity_type="dataset",
                entity_id="dataset-1",
                **invalid_fields,
            )
    finally:
        client.close()

    assert exc_info.value.code == "validation_error"
    assert requests == []


@pytest.mark.parametrize("status", ["drifted", "unresolved", None, "future-status"])
def test_client_suppresses_content_from_unverified_artifact_response(status) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/external-artifacts/resolve"
        data = {
            "observed_hash": "sha256:observed",
            "size_bytes": 8,
            "content_base64": "c2VudGluZWw=",
            "returned_bytes": 8,
            "detail": "Recomputed hash does not match content_hash.",
        }
        if status is not None:
            data["status"] = status
        return _json_response(
            200,
            {"data": data},
        )

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = client.resolve_external_artifact(
            entity_type="dataset",
            entity_id="dataset-1",
        )
    finally:
        client.close()

    if status is None:
        assert "status" not in result["data"]
    else:
        assert result["data"]["status"] == status
    assert result["data"]["observed_hash"] == "sha256:observed"
    assert result["data"]["size_bytes"] == 8
    assert result["data"]["content_base64"] is None
    assert result["data"]["returned_bytes"] == 0


def test_client_rejects_malformed_artifact_data_without_leaking_content() -> None:
    sentinel = "c2VudGluZWw="

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/external-artifacts/resolve"
        return _json_response(
            200,
            {
                "data": [
                    {
                        "status": "drifted",
                        "content_base64": sentinel,
                        "returned_bytes": 8,
                    }
                ]
            },
        )

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(mcp_server.LabTrackerAPIError) as exc_info:
            client.resolve_external_artifact(
                entity_type="dataset",
                entity_id="dataset-1",
            )
    finally:
        client.close()

    assert "object data" in str(exc_info.value)
    assert sentinel not in str(exc_info.value)


def test_artifact_content_filter_preserves_error_envelope() -> None:
    from lab_tracker.mcp_api_client import suppress_unverified_artifact_content

    payload = {
        "error": {"code": "not_found", "message": "Dataset does not exist."},
        "data": None,
    }

    assert suppress_unverified_artifact_content(payload) == payload


def test_client_does_not_remint_credentials_after_opaque_resolver_not_found() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/auth/login":
            return _json_response(
                200,
                {"data": {"access_token": "token-1"}},
            )
        if request.url.path == "/external-artifacts/resolve":
            assert request.headers["authorization"] == "Bearer token-1"
            return _json_response(
                404,
                {
                    "error": {
                        "code": "not_found",
                        "message": "Dataset does not exist.",
                        "issues": None,
                    }
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(
            base_url="http://testserver",
            username="service-user",
            password="secret",
        ),
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(mcp_server.LabTrackerAPIError) as captured_error:
            client.resolve_external_artifact(
                entity_type="dataset",
                entity_id="hidden-dataset",
            )
    finally:
        client.close()

    error = captured_error.value
    assert not isinstance(error, mcp_server.LabTrackerAPIAuthError)
    assert error.status_code == 404
    assert error.code == "not_found"
    assert str(error) == "Dataset does not exist."
    assert [request.url.path for request in captured] == [
        "/auth/login",
        "/external-artifacts/resolve",
    ]


def test_resolve_artifact_is_registered_read_tool() -> None:
    assert "lab_tracker_resolve_artifact" in {tool.__name__ for tool in READ_TOOLS}
    assert "lab_tracker_resolve_artifact" not in {tool.__name__ for tool in WRITE_TOOLS}


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"max_bytes": True},
        {"max_bytes": False},
        {"max_bytes": 1.0},
        {"max_bytes": "1"},
        {"max_bytes": 0},
        {"max_bytes": -1},
        {"max_bytes": MAX_INLINE_ARTIFACT_BYTES + 1},
        {"byte_start": True, "byte_end": 1},
        {"byte_start": 1.0, "byte_end": 2},
        {"byte_start": "1", "byte_end": 2},
        {"byte_start": -1, "byte_end": 2},
        {
            "byte_start": MAX_ARTIFACT_BYTE_OFFSET + 1,
            "byte_end": MAX_ARTIFACT_BYTE_OFFSET + 1,
        },
        {"byte_start": 0, "byte_end": MAX_ARTIFACT_BYTE_OFFSET + 1},
        {"byte_start": 1},
        {"byte_end": 1},
        {"byte_start": 2, "byte_end": 1},
    ],
)
def test_resolve_artifact_tool_rejects_invalid_bounds_before_client_acquisition(
    monkeypatch,
    invalid_fields,
) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    acquisitions = 0

    def unexpected_client():
        nonlocal acquisitions
        acquisitions += 1
        raise AssertionError("invalid artifact bounds acquired an API client")

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", unexpected_client)

    payload = read_tools.lab_tracker_resolve_artifact(
        entity_type="dataset",
        entity_id="dataset-1",
        **invalid_fields,
    )

    assert acquisitions == 0
    assert payload["data"] is None
    assert payload["error"]["code"] == "validation_error"
    assert payload["error"]["operation"] == "lab_tracker_resolve_artifact"


def test_resolve_artifact_tool_denies_direct_reference_through_http_application(
    client,
    admin_auth_headers,
    monkeypatch,
    tmp_path,
) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    content = b"operator-owned bytes"
    artifact = tmp_path / "private.bin"
    artifact.write_bytes(content)
    project_id = client.post(
        "/projects",
        json={"name": "MCP direct-reference denial"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can MCP bypass registered stores?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=admin_auth_headers,
    ).json()["data"]["question_id"]
    dataset_response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "source_system": "local",
                        "uri": artifact.as_uri(),
                        "content_hash": ("sha256:" + hashlib.sha256(content).hexdigest()),
                    }
                ]
            },
        },
        headers=admin_auth_headers,
    )
    assert dataset_response.status_code == 201, dataset_response.text
    dataset_id = dataset_response.json()["data"]["dataset_id"]

    class UnexpectedRegistry:
        def resolve_prepared(self, *_args, **_kwargs):
            raise AssertionError("MCP direct reference reached resolver dispatch")

    client.app.state.resolver_registry = UnexpectedRegistry()

    def bridge_to_application(request: httpx.Request) -> httpx.Response:
        response = client.request(
            request.method,
            request.url.path,
            json=json.loads(request.content),
            headers=admin_auth_headers,
        )
        return httpx.Response(response.status_code, json=response.json())

    api_client = mcp_server.LabTrackerAPIClient(
        mcp_server.MCPSettings(base_url="http://testserver"),
        transport=httpx.MockTransport(bridge_to_application),
    )
    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: api_client)

    try:
        payload = read_tools.lab_tracker_resolve_artifact(
            entity_type="dataset",
            entity_id=dataset_id,
        )
    finally:
        read_tools.close_cached_read_client()

    data = payload["data"]
    assert data["status"] == "unresolved"
    assert data["source_system"] == "store"
    assert data["uri"] == "store://[redacted]"
    assert data["observed_hash"] is None
    assert data["content_base64"] is None
    assert data["returned_bytes"] == 0
    assert artifact.as_uri() not in json.dumps(payload)
    assert content.decode() not in json.dumps(payload)


@pytest.mark.parametrize("status", ["drifted", "unresolved", None, "future-status"])
def test_resolve_artifact_tool_suppresses_unverified_content(monkeypatch, status) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    class FakeClient:
        def resolve_external_artifact(self, **_kwargs):
            data = {
                "observed_hash": "sha256:observed",
                "size_bytes": 8,
                "content_base64": "c2VudGluZWw=",
                "returned_bytes": 8,
            }
            if status is not None:
                data["status"] = status
            return {"data": data}

        def close(self) -> None:
            pass

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: FakeClient())

    try:
        payload = read_tools.lab_tracker_resolve_artifact(
            entity_type="dataset",
            entity_id="dataset-1",
        )
    finally:
        read_tools.close_cached_read_client()

    if status is None:
        assert "status" not in payload["data"]
    else:
        assert payload["data"]["status"] == status
    assert payload["data"]["observed_hash"] == "sha256:observed"
    assert payload["data"]["size_bytes"] == 8
    assert payload["data"]["content_base64"] is None
    assert payload["data"]["returned_bytes"] == 0
    assert payload["next_action"]["tool"] == "lab_tracker_get_claim_provenance"


def test_resolve_artifact_tool_rejects_malformed_data_without_leaking_content(
    monkeypatch,
) -> None:
    from lab_tracker.mcp_tools import read as read_tools

    sentinel = "c2VudGluZWw="

    class FakeClient:
        def resolve_external_artifact(self, **_kwargs):
            return {
                "data": [
                    {
                        "status": "drifted",
                        "content_base64": sentinel,
                        "returned_bytes": 8,
                    }
                ]
            }

        def close(self) -> None:
            pass

    read_tools.close_cached_read_client()
    monkeypatch.setattr(read_tools, "client_from_env", lambda: FakeClient())

    try:
        payload = read_tools.lab_tracker_resolve_artifact(
            entity_type="dataset",
            entity_id="dataset-1",
        )
    finally:
        read_tools.close_cached_read_client()

    assert payload["data"] is None
    assert payload["error"]["code"] == "lab_tracker_api_error"
    assert "object data" in payload["error"]["message"]
    assert sentinel not in json.dumps(payload)
