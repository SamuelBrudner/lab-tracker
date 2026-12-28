"""Preserve edits, access boundaries and retries during voice transcription."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from uuid import UUID

import httpx
import pytest

from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.auth import Role
from lab_tracker.graph_drafting import (
    GoogleGraphDraftClient,
    GraphDraftingError,
    OpenAIGraphDraftClient,
)
from tests.support.accounts import register_test_user


def _upload(client, headers, project_id, **data):
    return client.post(
        "/notes/upload-file",
        data={"project_id": project_id, **data},
        files={"file": ("voice.webm", b"audio", "audio/webm")},
        headers=headers,
    )


def _read(client, headers, path):
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


@contextmanager
def _pending_request(client, send):
    """Hold the provider response while a second HTTP request completes."""
    started = Event()
    resume = Event()

    class Provider:
        def transcribe_audio(self, **kwargs):
            if started.is_set():
                return {"text": kwargs.get("prompt") or "Second transcription"}
            started.set()
            if not resume.wait(timeout=15):
                raise TimeoutError("Transcription never resumed")
            return {"text": "First transcription"}

    client.app.state.graph_draft_client_factory = lambda settings: Provider()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(send)
        try:
            assert started.wait(timeout=10), "Transcription never started"
            yield pending
        finally:
            resume.set()


def _project(client, admin_auth_headers):
    response = client.post("/projects", json={"name": "Transcripts"}, headers=admin_auth_headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]["project_id"]


@pytest.fixture(
    params=[
        pytest.param("client", id="sqlite"),
        pytest.param("postgres_client", id="postgres", marks=pytest.mark.postgres),
    ]
)
def race_project(request):
    """Exercise the same overlapping requests on both database backends."""
    client = request.getfixturevalue(request.param)
    headers = register_test_user(client, role=Role.ADMIN).headers
    return client, headers, _project(client, headers)


@pytest.mark.parametrize("edit", ["correct", "clear", "transcribe", "confirm", "review"])
def test_delayed_transcript_keeps_the_newer_text_and_allows_an_explicit_retry(race_project, edit):
    client, headers, project = race_project
    uploaded = _upload(client, headers, project, transcribed_text="First draft")
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]

    def transcribe():
        return client.post(f"{path}/transcript", headers=headers)

    with _pending_request(client, transcribe) as pending:
        if edit == "transcribe":
            newer = transcribe()
        elif edit == "confirm":
            # The later transcription confirms the first draft verbatim.
            newer = client.post(
                f"{path}/transcript", headers=headers, json={"prompt": "First draft"}
            )
        elif edit == "review":
            # The editor records a human review even when the original wording is correct.
            metadata = {
                **uploaded.json()["data"]["metadata"],
                "transcript_edited_at": "2026-12-25T12:00:00Z",
                "transcript_status": "ready",
            }
            newer = client.patch(
                path,
                headers=headers,
                json={"transcribed_text": "First draft", "metadata": metadata},
            )
        else:
            text = "Human correction" if edit == "correct" else None
            newer = client.patch(path, json={"transcribed_text": text}, headers=headers)
        assert newer.status_code == 200, newer.text

    assert _read(client, headers, path) == newer.json()["data"]
    assert pending.result().status_code == 409
    retry = client.post(f"{path}/transcript", headers=headers, json={"prompt": "New reading"})
    assert retry.status_code == 200, retry.text
    assert _read(client, headers, path)["transcribed_text"] == "New reading"


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
@pytest.mark.parametrize("access", ["project", "admin"])
def test_losing_write_access_stops_a_pending_transcript(race_project, automatic, access):
    client, admin_auth_headers, project = race_project
    if access == "admin":
        member = register_test_user(client, role=Role.ADMIN)
        demote = f"/auth/users/{member.user_id}"
    else:
        member = register_test_user(client)
        members = f"/projects/{project}/members"
        joined = client.post(
            members,
            headers=admin_auth_headers,
            json={"user_id": member.user_id, "role": "contributor"},
        )
        assert joined.status_code == 201, joined.text
        demote = f"{members}/{member.user_id}"
    client.app.state.settings.auto_transcribe_voice_captures = automatic

    def submit():
        uploaded = _upload(client, member.headers, project)
        if automatic:
            return uploaded
        assert uploaded.status_code == 201, uploaded.text
        note_id = uploaded.json()["data"]["note_id"]
        return client.post(f"/notes/{note_id}/transcript", headers=member.headers)

    with _pending_request(client, submit) as pending:
        changed = client.patch(demote, json={"role": "viewer"}, headers=admin_auth_headers)
        assert changed.status_code == 200, changed.text

    response = pending.result()
    assert response.status_code == (201 if automatic else 403), response.text
    [note] = _read(client, admin_auth_headers, f"/notes?project_id={project}")
    path = "/notes/" + note["note_id"]
    assert note["transcribed_text"] is None
    assert "transcript_provider" not in note["metadata"]
    denied = client.post(f"{path}/transcript", headers=member.headers)
    assert denied.status_code == (401 if access == "admin" else 403)
    retry = client.post(f"{path}/transcript", headers=admin_auth_headers)
    assert retry.status_code == 200, retry.text
    assert _read(client, admin_auth_headers, path)["transcribed_text"] == "Second transcription"


def test_manual_transcription_preserves_metadata_edit_made_mid_flight(race_project):
    client, headers, project = race_project
    uploaded = _upload(client, headers, project)
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]

    with _pending_request(
        client, lambda: client.post(f"{path}/transcript", headers=headers)
    ) as job:
        edit = client.patch(path, headers=headers, json={"metadata": {"bench_flag": "checked"}})
        assert edit.status_code == 200, edit.text

    response = job.result()
    assert response.status_code == 200, response.text
    note = _read(client, headers, path)
    assert response.json()["data"] == note
    assert note["transcribed_text"] == "First transcription"
    assert note["metadata"]["transcript_status"] == "ready"
    assert note["metadata"]["bench_flag"] == "checked"


def test_duplicate_background_task_avoids_a_second_paid_transcription(race_project):
    client, headers, project = race_project
    client.app.state.settings.auto_transcribe_voice_captures = True

    class SecondProvider:
        def transcribe_audio(self, **kwargs):
            pytest.fail("The duplicate task sent the audio twice")

    with _pending_request(client, lambda: _upload(client, headers, project)) as upload:
        [note] = _read(client, headers, f"/notes?project_id={project}")
        with client.app.state.db_session_factory() as session:
            api = client.app.state.session_api_factory(session, surface="background")
            duplicate = api.auto_transcribe_voice_note(
                UUID(note["note_id"]),
                transcription_client=SecondProvider(),
                actor=system_auth_context(),
            )
        assert duplicate.transcribed_text is None

    assert upload.result().status_code == 201
    saved = _read(client, headers, "/notes/" + note["note_id"])
    assert saved["transcribed_text"] == "First transcription"


def test_auto_transcription_never_overwrites_human_edit_made_mid_flight(race_project):
    client, headers, project = race_project
    client.app.state.settings.auto_transcribe_voice_captures = True

    def upload():
        return _upload(
            client, headers, project, metadata=json.dumps({"transcript_status": "pending"})
        )

    with _pending_request(client, upload) as job:
        [note] = _read(client, headers, f"/notes?project_id={project}")
        path = "/notes/" + note["note_id"]
        edit = client.patch(path, headers=headers, json={"transcribed_text": "Human correction"})
        assert edit.status_code == 200, edit.text

    assert job.result().status_code == 201
    saved = _read(client, headers, path)
    assert saved["transcribed_text"] == "Human correction"
    assert saved["metadata"]["transcript_status"] == "pending"


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
@pytest.mark.parametrize(
    ("unavailable", "close_fails"),
    [(False, True), (True, False), (True, True)],
    ids=["cleanup", "quota", "quota-and-cleanup"],
)
def test_provider_failures_preserve_the_result_and_keep_credentials_private(
    client, admin_auth_headers, caplog, automatic, unavailable, close_fails
):
    project = _project(client, admin_auth_headers)
    secret = "demo-credential"
    settings = client.app.state.settings
    settings.auto_transcribe_voice_captures = automatic
    settings.openai_api_key = secret

    class Provider:
        def transcribe_audio(self, **kwargs):
            if unavailable:
                raise GraphDraftingError(f"quota exceeded for {secret}")
            return {"text": "New transcript"}

        def close(self):
            if close_fails:
                raise OSError(f"connection reset for {secret}")

    client.app.state.graph_draft_client_factory = lambda settings: Provider()
    headers = admin_auth_headers
    uploaded = _upload(client, headers, project)
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]
    if not automatic:
        response = client.post(f"{path}/transcript", headers=headers)
        assert response.status_code == (422 if unavailable else 200), response.text
        if unavailable:
            assert "quota exceeded" in response.text
        assert secret not in response.text
    if unavailable:
        assert _read(client, headers, path)["transcribed_text"] is None
        if automatic:
            assert "quota exceeded" in caplog.text
        unavailable = False
        retry = client.post(f"{path}/transcript", headers=headers)
        assert retry.status_code == 200, retry.text
    assert _read(client, headers, path)["transcribed_text"] == "New transcript"
    assert secret not in caplog.text


def _google_reply(*parts, finish="STOP"):
    return {
        "candidates": [
            {"finishReason": finish, "content": {"parts": list(parts)}},
        ]
    }


def _voice_provider(client, provider, respond):
    client.app.state.graph_draft_client_factory = lambda settings: provider(
        api_key="demo-key",
        model="test",
        transport=httpx.MockTransport(respond),
    )


def test_google_transcription_saves_all_spoken_text_and_no_reasoning(client, admin_auth_headers):
    headers = admin_auth_headers
    uploaded = _upload(client, headers, _project(client, headers))
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]
    reply = _google_reply(
        {"thought": True, "text": "Thinking about the recording."},
        {"text": "Pulse at noon."},
        {"text": " No response."},
    )
    reply["candidates"].extend(_google_reply({"text": "An alternative."})["candidates"])
    _voice_provider(client, GoogleGraphDraftClient, lambda request: httpx.Response(200, json=reply))

    response = client.post(f"{path}/transcript", headers=headers)
    assert response.status_code == 200, response.text
    saved = _read(client, headers, path)
    assert saved["transcribed_text"] == "Pulse at noon. No response."
    assert saved["metadata"]["transcript_status"] == "ready"


@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
@pytest.mark.parametrize(
    ("provider", "status", "failure", "message"),
    [
        (
            GoogleGraphDraftClient,
            200,
            _google_reply({"text": "Incomplete spoken words."}, finish="MAX_TOKENS"),
            "output limit",
        ),
        (
            GoogleGraphDraftClient,
            200,
            _google_reply({"text": "Incomplete spoken words.", "thought": True}),
            "complete transcript",
        ),
        (GoogleGraphDraftClient, 200, {"candidates": 1}, "complete transcript"),
        (
            GoogleGraphDraftClient,
            200,
            _google_reply({"text": "Incomplete spoken words."}, {"text": None}),
            "complete transcript",
        ),
        (GoogleGraphDraftClient, 307, _google_reply({"text": "Incomplete spoken words."}), "307"),
        (OpenAIGraphDraftClient, 307, {"text": "Incomplete spoken words."}, "307"),
        (OpenAIGraphDraftClient, 206, {"text": "Incomplete spoken words."}, "206"),
        (
            OpenAIGraphDraftClient,
            200,
            {"text": "Incomplete spoken words.", "error": {"message": "quota"}},
            "did not complete",
        ),
        (
            GoogleGraphDraftClient,
            200,
            {**_google_reply({"text": "Incomplete spoken words."}), "error": {"code": 429}},
            "did not complete",
        ),
        (
            OpenAIGraphDraftClient,
            200,
            {"text": "Incomplete spoken words.\x00more"},
            "invalid text",
        ),
        (
            GoogleGraphDraftClient,
            200,
            _google_reply({"text": "Incomplete spoken words.\ud800"}),
            "invalid text",
        ),
    ],
    ids=[
        "truncated",
        "thought-only",
        "malformed",
        "damaged-part",
        "google-redirect",
        "openai-redirect",
        "partial",
        "openai-error",
        "google-error",
        "embedded-nul",
        "unpaired-surrogate",
    ],
)
def test_unfinished_voice_response_stays_retryable(
    client, admin_auth_headers, caplog, automatic, provider, status, failure, message
):
    headers = admin_auth_headers
    project = _project(client, headers)
    client.app.state.settings.auto_transcribe_voice_captures = automatic
    ready = False

    def respond(request):
        if not ready:
            # A provider can send a JSON escape that has no UTF-8 representation.
            return httpx.Response(status, content=json.dumps(failure).encode())
        final = {"text": "Pulse at noon."}
        answer = _google_reply(final) if provider is GoogleGraphDraftClient else final
        return httpx.Response(200, json=answer)

    _voice_provider(client, provider, respond)
    original = None if automatic else "Keep the manual draft."
    uploaded = _upload(
        client, headers, project, **({"transcribed_text": original} if original else {})
    )
    assert uploaded.status_code == 201, uploaded.text
    path = "/notes/" + uploaded.json()["data"]["note_id"]
    if automatic:
        assert message in caplog.text
    else:
        response = client.post(f"{path}/transcript", headers=headers)
        assert response.status_code == 422, response.text
        assert "Incomplete spoken words." not in response.text
        assert message in response.text

    saved = _read(client, headers, path)
    assert saved["transcribed_text"] == original
    assert "transcript_generated_at" not in saved["metadata"]
    assert "Incomplete spoken words." not in caplog.text

    ready = True
    retried = client.post(f"{path}/transcript", headers=headers)
    assert retried.status_code == 200, retried.text
    assert _read(client, headers, path)["transcribed_text"] == "Pulse at noon."


@pytest.mark.parametrize("automatic", [False, True], ids=["typed", "corrected"])
def test_voice_upload_retry_returns_a_reviewed_transcript_without_replacing_it(
    client, admin_auth_headers, automatic
):
    headers = admin_auth_headers
    project = _project(client, headers)
    client.app.state.settings.auto_transcribe_voice_captures = automatic
    _voice_provider(
        client,
        OpenAIGraphDraftClient,
        lambda request: httpx.Response(200, json={"text": "Initial draft"}),
    )
    submitted = {
        "client_capture_id": "offline-memo",
        "metadata": json.dumps({"capture_hint": "Window", "transcript_status": "pending"}),
    }
    first = _upload(client, headers, project, **submitted)
    assert first.status_code == 201, first.text
    path = "/notes/" + first.json()["data"]["note_id"]
    current = _read(client, headers, path)
    assert current["transcribed_text"] == ("Initial draft" if automatic else None)
    reviewed = {
        "transcribed_text": "Human correction",
        "metadata": {
            **current["metadata"],
            "transcript_edited_at": "2026-12-26T12:00:00Z",
            "transcript_status": "ready",
        },
    }
    edited = client.patch(path, json=reviewed, headers=headers)
    assert edited.status_code == 200, edited.text

    # The offline device is still waiting for its upload receipt.
    replay = _upload(client, headers, project, **submitted)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == edited.json()["data"]
    for change in (
        {"transcribed_text": "Replacement"},
        {"metadata": json.dumps({"capture_hint": "Door"})},
    ):
        changed = _upload(client, headers, project, **{**submitted, **change})
        assert changed.status_code == 409, changed.text
    assert _read(client, headers, f"/notes?project_id={project}") == [edited.json()["data"]]


@pytest.mark.parametrize("provider", [OpenAIGraphDraftClient, GoogleGraphDraftClient])
def test_unreadable_quota_message_keeps_the_draft_retryable(client, admin_auth_headers, provider):
    headers = admin_auth_headers
    project = _project(client, headers)
    first = _upload(client, headers, project, transcribed_text="Keep draft")
    note = first.json()["data"]
    path = f"/notes/{note['note_id']}"
    failure = {"error": {"message": "quota \ud800 exceeded for demo-key"}}
    _voice_provider(
        client, provider, lambda request: httpx.Response(429, content=json.dumps(failure).encode())
    )
    response = client.post(f"{path}/transcript", headers=headers)
    assert response.status_code == 422, response.text
    assert "quota" in response.text
    assert "demo-key" not in response.text
    assert _read(client, headers, path) == note
    final = {"text": "Reviewed recording."}
    reply = _google_reply(final) if provider is GoogleGraphDraftClient else final
    _voice_provider(client, provider, lambda request: httpx.Response(200, json=reply))
    retried = client.post(f"{path}/transcript", headers=headers)
    assert retried.status_code == 200, retried.text
    assert _read(client, headers, path)["transcribed_text"] == "Reviewed recording."
