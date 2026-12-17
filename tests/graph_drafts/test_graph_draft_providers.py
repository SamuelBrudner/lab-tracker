from __future__ import annotations

import base64
import json
import logging
import traceback
from contextlib import closing
from email import policy
from email.parser import BytesParser
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError

from lab_tracker.config import Settings
from lab_tracker.graph_drafting import (
    AnthropicGraphDraftClient,
    GoogleGraphDraftClient,
    GraphDraftingError,
    GraphDraftOutputTruncatedError,
    OpenAIGraphDraftClient,
    make_graph_draft_client,
)


def test_openai_graph_draft_client_sends_responses_image_and_strict_schema() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "summary": "ok",
                        "uncertain_fields": [],
                        "clarification_requests": [],
                        "operations": [],
                    }
                )
            },
        )

    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-5.6-sol",
        reasoning_effort="max",
        reasoning_mode="pro",
        transport=httpx.MockTransport(handler),
    )

    result = client.draft_from_image(
        image_bytes=b"image",
        content_type="image/png",
        project_context={"project": {"name": "Context"}},
    )

    assert result == {
        "summary": "ok",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [],
    }
    request = requests[0]
    assert request["model"] == "gpt-5.6-sol"
    assert request["reasoning"] == {"effort": "max", "mode": "pro"}
    assert "parent_question_ids" in request["instructions"]
    assert request["input"][0]["content"][1]["type"] == "input_image"
    assert request["input"][0]["content"][1]["image_url"].startswith("data:image/png;base64,")
    assert request["text"]["format"]["type"] == "json_schema"
    assert request["text"]["format"]["strict"] is True
    assert request["text"]["format"]["schema"]["additionalProperties"] is False
    client.close()


def test_openai_graph_draft_client_embeds_extra_reviewer_images() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "summary": "ok",
                        "uncertain_fields": [],
                        "clarification_requests": [],
                        "operations": [],
                    }
                )
            },
        )

    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-test",
        transport=httpx.MockTransport(handler),
    )

    client.draft_from_note(
        graph_context={"project": {"name": "Context"}},
        source_artifacts=[{"transcript_text": "existing note text"}],
        extra_images=[{"image_bytes": b"reviewer-image", "content_type": "image/png"}],
    )

    content = requests[0]["input"][0]["content"]
    assert "reasoning" not in requests[0]
    image_items = [item for item in content if item["type"] == "input_image"]
    assert len(image_items) == 1
    assert image_items[0]["image_url"].startswith("data:image/png;base64,")
    client.close()


def test_openai_graph_draft_client_rejects_non_image_extra() -> None:
    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )
    with pytest.raises(GraphDraftingError):
        client.draft_from_note(
            graph_context={},
            source_artifacts=[{"transcript_text": "existing note text"}],
            extra_images=[{"image_bytes": b"data", "content_type": "application/pdf"}],
        )
    client.close()


def test_openai_graph_draft_client_reports_setup_and_api_errors() -> None:
    missing_key = OpenAIGraphDraftClient(
        api_key="",
        model="gpt-test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )

    with pytest.raises(GraphDraftingError, match="OPENAI_API_KEY"):
        missing_key.draft_from_image(
            image_bytes=b"image",
            content_type="image/png",
            project_context={},
        )

    api_failure = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, json={"error": {"message": "boom"}})
        ),
    )

    with pytest.raises(GraphDraftingError, match="boom"):
        api_failure.draft_from_image(
            image_bytes=b"image",
            content_type="image/png",
            project_context={},
        )
    missing_key.close()
    api_failure.close()


def test_openai_graph_draft_client_reports_refusals_and_malformed_json() -> None:
    refusal = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"output": [{"content": [{"type": "refusal", "refusal": "no"}]}]},
            )
        ),
    )

    with pytest.raises(GraphDraftingError, match="no"):
        refusal.draft_from_image(
            image_bytes=b"image",
            content_type="image/png",
            project_context={},
        )

    malformed = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"output_text": "not json"})
        ),
    )

    with pytest.raises(GraphDraftingError, match="malformed"):
        malformed.draft_from_image(
            image_bytes=b"image",
            content_type="image/png",
            project_context={},
        )
    refusal.close()
    malformed.close()


def test_openai_graph_draft_client_transcribes_audio_with_configured_model() -> None:
    audio = b"\x1aE\xdf\xa3\x00voice\r\n\xff"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/audio/transcriptions"
        assert request.headers["authorization"] == "Bearer test-key"
        header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        form = BytesParser(policy=policy.default).parsebytes(header + request.content)
        assert form.get_content_type() == "multipart/form-data"
        fields = {
            part.get_param("name", header="content-disposition"): part for part in form.iter_parts()
        }
        assert fields["model"].get_content() == "gpt-transcribe-test"
        assert fields["response_format"].get_content() == "json"
        assert fields["prompt"].get_content() == "Rig 2"
        recording = fields["file"]
        assert recording.get_filename() == "voice.webm"
        assert recording.get_content_type() == "audio/webm"
        assert recording.get_content() == audio
        return httpx.Response(200, json={"text": "Fly 12 tracked well."})

    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-test",
        transcription_model="gpt-transcribe-test",
        transport=httpx.MockTransport(handler),
    )

    with closing(client):
        result = client.transcribe_audio(
            audio_bytes=audio,
            filename="voice.webm",
            content_type="audio/webm",
            prompt="Rig 2",
        )

    assert result["text"] == "Fly 12 tracked well."


def test_openai_graph_draft_client_drafts_from_batch_sends_packet() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content.decode("utf-8"))
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "summary": "batch ok",
                        "uncertain_fields": [],
                        "clarification_requests": [],
                        "operations": [],
                    }
                )
            },
        )

    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-5.6-sol",
        reasoning_effort="max",
        reasoning_mode="pro",
        transport=httpx.MockTransport(handler),
    )

    batch_context = {
        "mode": "graph_batch",
        "batch_notes": [
            {"id": "11111111-1111-1111-1111-111111111111", "preview": "fly 12"},
            {"id": "22222222-2222-2222-2222-222222222222", "preview": "fly 13"},
        ],
        "projects": [],
    }
    result = client.draft_from_batch(
        batch_context=batch_context,
        user_hint="prefer linking over creating",
    )

    assert result["summary"] == "batch ok"
    request = requests[0]
    assert request["model"] == "gpt-5.6-sol"
    assert request["reasoning"] == {"effort": "max", "mode": "pro"}
    assert "daily batch" in request["instructions"]
    user_text = request["input"][0]["content"][0]["text"]
    assert "Batch size: 2 notes" in user_text
    assert "prefer linking over creating" in user_text
    assert "graph_batch" in user_text
    assert request["text"]["format"]["schema"]["additionalProperties"] is False
    client.close()


_EMPTY_PATCH_TEXT = json.dumps(
    {"summary": "ok", "uncertain_fields": [], "clarification_requests": [], "operations": []}
)


_SCHEMA_PREFIX = "Return only valid JSON matching this schema: "


_BATCH_CONTEXT = {"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}


_NOTE_ARTIFACTS = [{"type": "text", "raw_content_preview": "fly 12"}]


def _schema_in_system_text(system: str) -> dict[str, Any]:
    return json.loads(system.split(_SCHEMA_PREFIX, 1)[1])


def test_openai_requires_capture_setup_tips_only_on_batch_requests() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"output_text": _EMPTY_PATCH_TEXT})

    client = OpenAIGraphDraftClient(
        api_key="test-key", model="gpt-test", transport=httpx.MockTransport(handler)
    )

    client.draft_from_batch(batch_context=dict(_BATCH_CONTEXT))
    client.draft_from_note(graph_context={}, source_artifacts=_NOTE_ARTIFACTS)
    client.draft_from_analysis_evidence(evidence_text="method_hash=abc", project_context={})

    batch_request, *scoped_requests = requests
    batch_format = batch_request["text"]["format"]
    assert batch_format["strict"] is True
    assert "capture_setup_recommendations" in batch_format["schema"]["required"]
    assert "capture_setup_recommendations" in batch_format["schema"]["properties"]
    assert "capture_setup_recommendations" in batch_request["instructions"]
    for scoped in scoped_requests:
        schema = scoped["text"]["format"]["schema"]
        assert "capture_setup_recommendations" not in schema["properties"]
        assert "capture_setup_recommendations" not in schema["required"]
        assert "capture_setup_recommendations" not in scoped["instructions"]
    client.close()


def test_anthropic_and_google_append_the_tip_schema_only_to_batch_requests() -> None:
    anthropic_requests: list[dict[str, Any]] = []
    google_requests: list[dict[str, Any]] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        anthropic_requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"content": [{"type": "text", "text": _EMPTY_PATCH_TEXT}]})

    def google_handler(request: httpx.Request) -> httpx.Response:
        google_requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": _EMPTY_PATCH_TEXT}]}}]}
        )

    anthropic = AnthropicGraphDraftClient(
        api_key="anthropic-key",
        model="claude-test",
        transport=httpx.MockTransport(anthropic_handler),
    )
    google = GoogleGraphDraftClient(
        api_key="google-key", model="gemini-test", transport=httpx.MockTransport(google_handler)
    )
    for client in (anthropic, google):
        client.draft_from_batch(batch_context=dict(_BATCH_CONTEXT))
        client.draft_from_note(graph_context={}, source_artifacts=_NOTE_ARTIFACTS)
        client.draft_from_analysis_evidence(evidence_text="method_hash=abc", project_context={})

    systems = {
        "anthropic": [request["system"] for request in anthropic_requests],
        "google": [request["systemInstruction"]["parts"][0]["text"] for request in google_requests],
    }
    for batch_system, note_system, analysis_system in systems.values():
        batch_schema = _schema_in_system_text(batch_system)
        assert "capture_setup_recommendations" in batch_schema["properties"]
        assert "capture_setup_recommendations" in batch_schema["required"]
        for scoped in (note_system, analysis_system):
            assert "capture_setup_recommendations" not in scoped
            assert (
                "capture_setup_recommendations" not in _schema_in_system_text(scoped)["properties"]
            )
    anthropic.close()
    google.close()


def test_openai_graph_draft_client_draft_from_batch_requires_notes() -> None:
    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-batch-test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )

    with pytest.raises(GraphDraftingError, match="no notes"):
        client.draft_from_batch(batch_context={"mode": "graph_batch", "batch_notes": []})
    client.close()


def test_openai_graph_draft_client_draft_from_batch_requires_api_key() -> None:
    client = OpenAIGraphDraftClient(
        api_key="",
        model="gpt-batch-test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )

    with pytest.raises(GraphDraftingError, match="OPENAI_API_KEY"):
        client.draft_from_batch(batch_context={"mode": "graph_batch", "batch_notes": [{"id": "x"}]})
    client.close()


def test_openai_graph_draft_client_drafts_from_analysis_evidence_sends_packet() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "summary": "analysis ok",
                        "uncertain_fields": [],
                        "clarification_requests": [],
                        "operations": [],
                    }
                )
            },
        )

    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-5.6-sol",
        reasoning_effort="max",
        reasoning_mode="pro",
        transport=httpx.MockTransport(handler),
    )

    result = client.draft_from_analysis_evidence(
        evidence_text="method_hash=abc123\nFitted firing rate vs contrast.",
        project_context={"project": {"id": "p1"}},
    )

    assert result["summary"] == "analysis ok"
    request = requests[0]
    assert request["model"] == "gpt-5.6-sol"
    assert request["reasoning"] == {"effort": "max", "mode": "pro"}
    assert "analysis evidence" in request["instructions"]
    user_text = request["input"][0]["content"][0]["text"]
    assert "method_hash=abc123" in user_text
    assert '"id": "p1"' in user_text
    assert request["text"]["format"]["schema"]["additionalProperties"] is False
    client.close()


def test_openai_graph_draft_client_analysis_evidence_requires_text() -> None:
    client = OpenAIGraphDraftClient(
        api_key="test-key",
        model="gpt-analysis-test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    )

    with pytest.raises(GraphDraftingError, match="evidence is empty"):
        client.draft_from_analysis_evidence(evidence_text="   ", project_context={})
    client.close()


def test_make_graph_draft_client_returns_openai_by_default() -> None:
    settings = Settings(
        environment="local",
        auth_enabled=False,
        graph_draft_provider="openai",
        openai_api_key="test-key",
        openai_model="gpt-5.6-sol",
        openai_reasoning_effort="max",
        openai_reasoning_mode="pro",
    )
    client = make_graph_draft_client(settings)
    try:
        assert isinstance(client, OpenAIGraphDraftClient)
        assert client.model == "gpt-5.6-sol"
        assert client.reasoning_effort == "max"
        assert client.reasoning_mode == "pro"
    finally:
        client.close()


def test_anthropic_graph_draft_client_drafts_note_and_batch() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "summary": "anthropic ok",
                                "uncertain_fields": [],
                                "clarification_requests": [],
                                "operations": [],
                            }
                        ),
                    }
                ]
            },
        )

    client = AnthropicGraphDraftClient(
        api_key="anthropic-key",
        model="claude-test",
        transport=httpx.MockTransport(handler),
    )

    note_result = client.draft_from_note(
        graph_context={"project": {"id": "p1"}},
        source_artifacts=[{"type": "text", "raw_content_preview": "fly 12"}],
    )
    batch_result = client.draft_from_batch(
        batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]},
    )

    assert note_result["summary"] == "anthropic ok"
    assert batch_result["summary"] == "anthropic ok"
    assert requests[0]["model"] == "claude-test"
    assert "json" in requests[0]["system"].lower()
    assert "daily batch" in requests[1]["system"]
    with pytest.raises(GraphDraftingError, match="does not support native audio"):
        client.transcribe_audio(
            audio_bytes=b"audio",
            filename="voice.webm",
            content_type="audio/webm",
        )
    client.close()


def test_google_graph_draft_client_drafts_and_transcribes() -> None:
    audio = b"\x1aE\xdf\xa3\x00voice\r\n\xff"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1beta/models/gemini-test:generateContent"
        assert request.url.query == b""
        assert request.headers["x-goog-api-key"] == "google-key"
        body = json.loads(request.content)
        parts = body["contents"][0]["parts"]
        recordings = [part["inline_data"] for part in parts if "inline_data" in part]
        if recordings:
            (recording,) = recordings
            assert recording["mime_type"] == "audio/webm"
            assert base64.b64decode(recording["data"], validate=True) == audio
            assert any(part.get("text") == "Rig 2" for part in parts)
            text = "Fly 12 tracked cleanly."
        else:
            assert body["generationConfig"]["response_mime_type"] == "application/json"
            text = json.dumps(
                {
                    "summary": "google ok",
                    "uncertain_fields": [],
                    "clarification_requests": [],
                    "operations": [],
                }
            )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": text}]}}]},
        )

    client = GoogleGraphDraftClient(
        api_key="google-key",
        model="gemini-test",
        transport=httpx.MockTransport(handler),
    )

    with closing(client):
        note_result = client.draft_from_note(
            graph_context={"project": {"id": "p1"}},
            source_artifacts=[{"type": "text", "raw_content_preview": "fly 12"}],
        )
        batch_result = client.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]},
        )
        transcript = client.transcribe_audio(
            audio_bytes=audio,
            filename="voice.webm",
            content_type="audio/webm",
            prompt="Rig 2",
        )
        analysis_result = client.draft_from_analysis_evidence(
            evidence_text="method_hash=abc123",
            project_context={"project": {"id": "p1"}},
        )

    assert note_result["summary"] == "google ok"
    assert batch_result["summary"] == "google ok"
    assert transcript["text"] == "Fly 12 tracked cleanly."
    assert analysis_result["summary"] == "google ok"


def test_google_request_info_log_contains_no_credential_url(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key = "nonstandard/google secret"
    # Alembic's logging fileConfig disables already-created non-root loggers.
    # Re-enable httpx explicitly so this remains a non-vacuous wire-log
    # regression regardless of which migration-backed test ran first.
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", False)
    client = GoogleGraphDraftClient(
        api_key=api_key,
        model="gemini-test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "summary": "ok",
                                                "uncertain_fields": [],
                                                "clarification_requests": [],
                                                "operations": [],
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        ),
    )

    with caplog.at_level(logging.INFO, logger="httpx"):
        client.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
        )

    assert "models/gemini-test:generateContent" in caplog.text
    assert api_key not in caplog.text
    assert "?key=" not in caplog.text
    client.close()


def test_provider_factory_returns_anthropic_and_google_clients() -> None:
    anthropic = make_graph_draft_client(
        Settings(
            environment="local",
            auth_enabled=False,
            graph_draft_provider="anthropic",
            anthropic_api_key="anthropic-key",
            anthropic_model="claude-test",
        )
    )
    google = make_graph_draft_client(
        Settings(
            environment="local",
            auth_enabled=False,
            graph_draft_provider="google",
            google_api_key="google-key",
            google_model="gemini-test",
        )
    )
    try:
        assert isinstance(anthropic, AnthropicGraphDraftClient)
        assert anthropic.model == "claude-test"
        assert isinstance(google, GoogleGraphDraftClient)
        assert google.model == "gemini-test"
    finally:
        anthropic.close()
        google.close()


def test_anthropic_and_google_clients_report_api_errors() -> None:
    anthropic = AnthropicGraphDraftClient(
        api_key="anthropic-key",
        model="claude-test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(429, json={"error": {"message": "slow down"}})
        ),
    )
    google = GoogleGraphDraftClient(
        api_key="google-key",
        model="gemini-test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, json={"error": {"message": "boom"}})
        ),
    )
    with pytest.raises(GraphDraftingError, match="slow down"):
        anthropic.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
        )
    with pytest.raises(GraphDraftingError, match="boom"):
        google.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
        )
    anthropic.close()
    google.close()


@pytest.mark.parametrize(
    "error_type",
    [httpx.ReadTimeout, httpx.RemoteProtocolError],
)
def test_google_transport_failures_redact_url_header_and_exception_chain(
    error_type: type[httpx.HTTPError],
) -> None:
    api_key = "nonstandard/google secret"
    encoded_key = quote(api_key, safe="")

    def handler(request: httpx.Request) -> httpx.Response:
        assert not request.url.query
        assert request.headers["x-goog-api-key"] == api_key
        raise error_type(
            f"network stalled for {request.url}?key={encoded_key}; x-goog-api-key: {api_key}",
            request=request,
        )

    client = GoogleGraphDraftClient(
        api_key=api_key,
        model="gemini-test",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(GraphDraftingError, match="Google request failed") as raised:
        client.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
        )

    rendered = "".join(
        traceback.format_exception(
            type(raised.value),
            raised.value,
            raised.value.__traceback__,
        )
    )
    assert "network stalled" in rendered
    assert api_key not in rendered
    assert encoded_key not in rendered
    assert "?key=" not in rendered
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    client.close()


def test_google_http_and_protocol_failures_redact_response_content() -> None:
    api_key = "nonstandard/google secret"
    encoded_key = quote(api_key, safe="")
    responses = iter(
        [
            httpx.Response(
                429,
                json={
                    "error": {
                        "message": (
                            "structured quota exceeded at "
                            f"https://provider.test/v1?key={api_key}&retry=true"
                        )
                    }
                },
            ),
            httpx.Response(
                429,
                text=(
                    "quota exceeded at "
                    f"https://provider.test/v1?key={api_key}&retry=true "
                    f"https%3A%2F%2Fprovider.test%2Fv1%3Fkey%3D{encoded_key}"
                ),
            ),
            httpx.Response(
                200,
                text=f"not-json response echoed ?key={api_key}",
            ),
        ]
    )

    client = GoogleGraphDraftClient(
        api_key=api_key,
        model="gemini-test",
        transport=httpx.MockTransport(lambda request: next(responses)),
    )

    with pytest.raises(
        GraphDraftingError,
        match="structured quota exceeded",
    ) as structured_http_failure:
        client.transcribe_audio(
            audio_bytes=b"audio",
            filename="voice.webm",
            content_type="audio/webm",
        )
    with pytest.raises(GraphDraftingError, match="quota exceeded") as text_http_failure:
        client.transcribe_audio(
            audio_bytes=b"audio",
            filename="voice.webm",
            content_type="audio/webm",
        )
    with pytest.raises(GraphDraftingError, match="non-JSON content") as protocol_failure:
        client.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
        )

    for error in (
        structured_http_failure.value,
        text_http_failure.value,
        protocol_failure.value,
    ):
        rendered = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        assert api_key not in rendered
        assert encoded_key not in rendered
        assert "?key=" not in rendered
        assert "%3Fkey%3D" not in rendered
    assert "Google returned HTTP 429" in str(text_http_failure.value)
    client.close()


@pytest.mark.parametrize(
    ("client_factory", "provider_name"),
    [
        (
            lambda transport: OpenAIGraphDraftClient(
                api_key="openai-key",
                model="gpt-test",
                transport=transport,
            ),
            "OpenAI",
        ),
        (
            lambda transport: AnthropicGraphDraftClient(
                api_key="anthropic-key",
                model="claude-test",
                transport=transport,
            ),
            "Anthropic",
        ),
        (
            lambda transport: GoogleGraphDraftClient(
                api_key="google-key",
                model="gemini-test",
                transport=transport,
            ),
            "Google",
        ),
    ],
)
def test_graph_draft_clients_wrap_transport_errors(client_factory, provider_name) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("network stalled", request=request)

    draft_client = client_factory(httpx.MockTransport(handler))
    try:
        with pytest.raises(GraphDraftingError, match=f"{provider_name} request failed"):
            draft_client.draft_from_batch(
                batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
            )
    finally:
        draft_client.close()


@pytest.mark.parametrize("provider", ["palantir", "agentic", "agentic-openai", "agentic_openai"])
def test_make_graph_draft_client_rejects_unknown_provider(provider: str) -> None:
    settings = Settings(
        environment="local",
        auth_enabled=False,
        graph_draft_provider=provider,
    )
    with pytest.raises(GraphDraftingError, match=provider):
        make_graph_draft_client(settings)


def test_agentic_provider_value_is_not_special_cased() -> None:
    settings = Settings(environment="local", graph_draft_provider="agentic")

    assert settings.graph_draft_provider == "agentic"
    assert settings.graph_draft_background_enabled is False
    with pytest.raises(GraphDraftingError, match="agentic"):
        make_graph_draft_client(settings)


def _anthropic_patch_response(*, stop_reason: str, text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"stop_reason": stop_reason, "content": [{"type": "text", "text": text}]},
    )


def test_anthropic_client_sends_configured_output_token_budget() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content.decode("utf-8")))
        return _anthropic_patch_response(
            stop_reason="end_turn",
            text=json.dumps({"summary": "ok", "operations": []}),
        )

    client = AnthropicGraphDraftClient(
        api_key="anthropic-key",
        model="claude-test",
        max_output_tokens=32000,
        transport=httpx.MockTransport(handler),
    )
    try:
        client.draft_from_batch(
            batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
        )
    finally:
        client.close()
    assert requests[0]["max_tokens"] == 32000

    configured = make_graph_draft_client(
        Settings(
            environment="local",
            auth_enabled=False,
            graph_draft_provider="anthropic",
            anthropic_api_key="anthropic-key",
            anthropic_max_output_tokens=24000,
        )
    )
    try:
        assert isinstance(configured, AnthropicGraphDraftClient)
        assert configured.max_output_tokens == 24000
    finally:
        configured.close()
    assert Settings(environment="local").anthropic_max_output_tokens == 16000


def test_settings_reject_non_positive_anthropic_output_budget() -> None:
    with pytest.raises(PydanticValidationError, match="anthropic_max_output_tokens"):
        Settings(environment="local", anthropic_max_output_tokens=0)


def test_anthropic_client_reports_output_truncation_explicitly() -> None:
    client = AnthropicGraphDraftClient(
        api_key="anthropic-key",
        model="claude-test",
        max_output_tokens=4096,
        transport=httpx.MockTransport(
            lambda request: _anthropic_patch_response(
                stop_reason="max_tokens",
                text='{"summary": "A long day narrative that was cut o',
            )
        ),
    )
    try:
        with pytest.raises(GraphDraftingError) as raised:
            client.draft_from_batch(
                batch_context={"mode": "graph_batch", "batch_notes": [{"id": "note-1"}]}
            )
    finally:
        client.close()

    assert isinstance(raised.value, GraphDraftOutputTruncatedError)
    message = str(raised.value)
    assert "4096" in message
    assert "LAB_TRACKER_ANTHROPIC_MAX_OUTPUT_TOKENS" in message
    assert "malformed" not in message
