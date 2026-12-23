from __future__ import annotations

import json
from concurrent.futures import (
    ThreadPoolExecutor,
)
from datetime import datetime, timezone
from threading import Event
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select

from lab_tracker.db_models import (
    GraphChangeSetModel,
    GraphDraftBatchRunModel,
    GraphDraftBatchSettingsModel,
    NoteModel,
)
from lab_tracker.graph_drafting import (
    GraphDraftOutputTruncatedError,
)
from lab_tracker.services import graph_draft_batch_policy as batch_policy
from tests.graph_drafts.context_helpers import api_datetime
from tests.support.drafts import create_project, process_next_background_run, stage_note
from tests.support.drafts_patches import batch_patch
from tests.support.drafts_providers import FakeBatchDraftClient


def test_background_run_now_enqueues_and_worker_processes(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Queued background note.")
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    client.app.state.settings.graph_draft_background_enabled = True

    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id, "user_hint": "queue it"},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    queued = response.json()["data"]
    assert queued["status"] == "pending"
    assert queued["change_set_id"] is None
    assert queued["source_note_ids"]
    assert fake_client.calls == []

    processed = process_next_background_run(client)

    assert processed.status.value == "ready"
    assert len(fake_client.calls) == 1
    assert fake_client.calls[0]["user_hint"] == "queue it"
    draft = client.get(f"/batches/{processed.change_set_id}", headers=admin_auth_headers)
    assert draft.status_code == 200
    assert draft.json()["data"]["status"] == "ready"


def test_background_run_now_rejoins_reserved_notes_and_only_queues_new_arrivals(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    first_note_id = stage_note(
        client,
        admin_auth_headers,
        project_id,
        "First note reserved by the pending run.",
    )
    client.app.state.settings.graph_draft_background_enabled = True

    first = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )
    duplicate = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )
    second_note_id = stage_note(
        client,
        admin_auth_headers,
        project_id,
        "A note that arrived after the first reservation.",
    )
    new_arrival = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert first.status_code == 201
    assert duplicate.status_code == 201
    assert new_arrival.status_code == 201
    first_run = first.json()["data"]
    assert duplicate.json()["data"]["run_id"] == first_run["run_id"]
    assert first_run["source_note_ids"] == [first_note_id]
    assert new_arrival.json()["data"]["run_id"] != first_run["run_id"]
    assert new_arrival.json()["data"]["source_note_ids"] == [second_note_id]
    assert set(first_run["source_note_ids"]).isdisjoint(
        new_arrival.json()["data"]["source_note_ids"]
    )


def test_explicit_replay_rejoins_the_active_run_that_owns_its_notes(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    first_note_id = stage_note(client, admin_auth_headers, project_id, "Pending note A.")
    second_note_id = stage_note(client, admin_auth_headers, project_id, "Pending note B.")
    with client.app.state.db_session_factory() as session:
        first_row = session.get(NoteModel, first_note_id)
        second_row = session.get(NoteModel, second_note_id)
        assert first_row is not None
        assert second_row is not None
        first_row.created_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
        first_row.updated_at = first_row.created_at
        second_row.created_at = datetime(2026, 1, 4, tzinfo=timezone.utc)
        second_row.updated_at = second_row.created_at
        session.commit()
    client.app.state.settings.graph_draft_background_enabled = True
    first_window = {
        "project_id": project_id,
        "since": "2026-01-01T00:00:00Z",
        "until": "2026-01-03T00:00:00Z",
    }
    second_window = {
        "project_id": project_id,
        "since": "2026-01-03T00:00:00Z",
        "until": "2026-01-05T00:00:00Z",
    }

    pending_a = client.post(
        "/batches/run-now",
        json=first_window,
        headers=admin_auth_headers,
    )
    pending_b = client.post(
        "/batches/run-now",
        json=second_window,
        headers=admin_auth_headers,
    )
    replay_a = client.post(
        "/batches/run-now",
        json=first_window,
        headers=admin_auth_headers,
    )

    assert pending_a.status_code == 201
    assert pending_b.status_code == 201
    assert replay_a.status_code == 201
    assert pending_a.json()["data"]["source_note_ids"] == [first_note_id]
    assert pending_b.json()["data"]["source_note_ids"] == [second_note_id]
    assert pending_b.json()["data"]["run_id"] != pending_a.json()["data"]["run_id"]
    assert replay_a.json()["data"]["run_id"] == pending_a.json()["data"]["run_id"]


def test_concurrent_inline_run_now_calls_share_one_provider_run(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "One concurrently requested note.")
    entered_provider = Event()
    release_provider = Event()

    class BlockingBatchDraftClient(FakeBatchDraftClient):
        def draft_from_batch(
            self,
            *,
            batch_context: dict[str, Any],
            user_hint: str | None = None,
        ) -> dict[str, Any]:
            self.calls.append({"batch_context": batch_context, "user_hint": user_hint})
            entered_provider.set()
            if not release_provider.wait(timeout=5):
                raise AssertionError("Timed out waiting to release the provider call.")
            return self.patch

    fake_client = BlockingBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client

    def run_now():
        return client.post(
            "/batches/run-now",
            json={"project_id": project_id},
            headers=admin_auth_headers,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(run_now)
        assert entered_provider.wait(timeout=5)
        second_future = executor.submit(run_now)
        try:
            # The live claim is visible before provider I/O, so an idempotent
            # replay can immediately rejoin the RUNNING row instead of waiting
            # for the first provider call to finish.
            second = second_future.result(timeout=1)
            assert second.json()["data"]["status"] == "running"
        finally:
            release_provider.set()
        first = first_future.result(timeout=5)

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["data"]["run_id"] == first.json()["data"]["run_id"]
    assert second.json()["data"]["batch_key"] == first.json()["data"]["batch_key"]
    assert len(fake_client.calls) == 1


def test_background_worker_redacts_configured_provider_secret_from_failed_run(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    api_key = "nonstandard queued/google secret"
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Queued background failure.")
    client.app.state.settings.google_api_key = api_key
    client.app.state.settings.graph_draft_background_enabled = True

    def failing_factory(settings):  # noqa: ANN001
        raise RuntimeError(
            f"provider factory unavailable for {api_key} at https://provider.test/v1?key={api_key}"
        )

    client.app.state.graph_draft_client_factory = failing_factory
    queued_response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert queued_response.status_code == 201
    queued = queued_response.json()["data"]
    assert queued["status"] == "pending"

    processed = process_next_background_run(client)

    assert processed.status.value == "failed"
    assert processed.error_metadata["category"] == "worker_error"
    message = str(processed.error_metadata["message"])
    assert "provider factory unavailable" in message
    assert api_key not in message
    assert "?key=" not in message
    with client.app.state.db_session_factory() as session:
        persisted = session.get(GraphDraftBatchRunModel, queued["run_id"])
        assert persisted is not None
        assert persisted.error_metadata == processed.error_metadata


def test_batch_run_is_idempotent_for_same_window(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = stage_note(client, admin_auth_headers, project_id, "One staged note.")
    with client.app.state.db_session_factory() as session:
        row = session.get(NoteModel, note_id)
        row.created_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
        row.updated_at = row.created_at
        session.commit()
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client
    window = {
        "project_id": project_id,
        "since": "2026-01-01T00:00:00Z",
        "until": "2026-01-03T00:00:00Z",
    }

    first = client.post("/batches/run-now", json=window, headers=admin_auth_headers)
    second = client.post("/batches/run-now", json=window, headers=admin_auth_headers)

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["data"]["run_id"] == first.json()["data"]["run_id"]
    assert second.json()["data"]["change_set_id"] == first.json()["data"]["change_set_id"]
    assert len(fake_client.calls) == 1


def test_explicit_window_replay_honors_a_pre_stable_key_success(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = stage_note(client, admin_auth_headers, project_id, "Pre-upgrade batch note.")
    with client.app.state.db_session_factory() as session:
        row = session.get(NoteModel, note_id)
        assert row is not None
        row.created_at = datetime(2026, 2, 2, tzinfo=timezone.utc)
        row.updated_at = row.created_at
        session.commit()
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda _settings: fake_client
    window = {
        "project_id": project_id,
        "since": "2026-02-01T00:00:00Z",
        "until": "2026-02-03T00:00:00Z",
    }

    first = client.post("/batches/run-now", json=window, headers=admin_auth_headers)
    assert first.status_code == 201
    first_run = first.json()["data"]
    legacy_key = batch_policy.make_batch_key(
        project_id=UUID(project_id),
        since=api_datetime(first_run["window_start"]),
        until=api_datetime(first_run["window_end"]),
        note_ids=[UUID(value) for value in first_run["source_note_ids"]],
        review_assignee=first_run["review_assignee"],
        review_assignee_user_id=UUID(first_run["review_assignee_user_id"]),
    )
    assert legacy_key != first_run["batch_key"]
    with client.app.state.db_session_factory() as session:
        run_row = session.get(GraphDraftBatchRunModel, first_run["run_id"])
        change_set_row = session.get(
            GraphChangeSetModel,
            first_run["change_set_id"],
        )
        assert run_row is not None
        assert change_set_row is not None
        run_row.batch_key = legacy_key
        change_set_row.batch_key = legacy_key
        session.commit()

    replay = client.post("/batches/run-now", json=window, headers=admin_auth_headers)

    assert replay.status_code == 201
    assert replay.json()["data"]["run_id"] == first_run["run_id"]
    assert replay.json()["data"]["batch_key"] == legacy_key
    assert len(fake_client.calls) == 1


def test_failed_batch_advances_the_stable_key_generation_for_an_explicit_retry(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    note_id = stage_note(client, admin_auth_headers, project_id, "Retry this failed batch.")
    created_clients: list[FakeBatchDraftClient] = []

    def failing_factory(_settings):
        draft_client = FakeBatchDraftClient(
            batch_patch(project_id),
            fail_attempts=10,
        )
        created_clients.append(draft_client)
        return draft_client

    client.app.state.graph_draft_client_factory = failing_factory
    window = {
        "project_id": project_id,
        "since": "1970-01-01T00:00:00Z",
        "until": "2099-01-01T00:00:00Z",
    }

    first = client.post("/batches/run-now", json=window, headers=admin_auth_headers)
    retry = client.post("/batches/run-now", json=window, headers=admin_auth_headers)

    assert first.status_code == 201
    assert retry.status_code == 201
    first_run = first.json()["data"]
    retry_run = retry.json()["data"]
    assert first_run["status"] == "failed"
    assert retry_run["status"] == "failed"
    assert first_run["source_note_ids"] == [note_id]
    assert retry_run["source_note_ids"] == [note_id]
    assert retry_run["run_id"] != first_run["run_id"]
    assert retry_run["batch_key"] != first_run["batch_key"]
    assert [len(draft_client.calls) for draft_client in created_clients] == [3, 3]


def test_batch_retry_and_dead_letter_paths_are_persisted(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Retry this staged note.")
    retry_client = FakeBatchDraftClient(batch_patch(project_id), fail_attempts=2)
    client.app.state.graph_draft_client_factory = lambda settings: retry_client

    retry_response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert retry_response.status_code == 201
    assert retry_response.json()["data"]["status"] == "ready"
    assert len(retry_client.calls) == 3

    bad_patch = {
        "summary": "bad",
        "uncertain_fields": [],
        "clarification_requests": [],
        "operations": [
            {
                "client_ref": None,
                "op": "delete",
                "entity_type": "question",
                "semantic_type": "suggest_new_question",
                "target_entity_id": None,
                "payload_json": "{}",
                "rationale": "Unsupported op.",
                "confidence": 0.2,
                "source_refs": [],
            }
        ],
    }
    stage_note(client, admin_auth_headers, project_id, "This note triggers invalid JSON shape.")
    dead_letter_client = FakeBatchDraftClient(bad_patch)
    client.app.state.graph_draft_client_factory = lambda settings: dead_letter_client

    failed_response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert failed_response.status_code == 201
    failed_run = failed_response.json()["data"]
    assert failed_run["status"] == "failed"
    assert failed_run["error_metadata"]["category"] == "validation_error"
    draft = client.get(f"/batches/{failed_run['change_set_id']}", headers=admin_auth_headers)
    assert draft.json()["data"]["status"] == "failed"
    assert draft.json()["data"]["error_metadata"]["input_snapshot"]["source_note_ids"]


def test_batch_output_truncation_fails_without_retrying(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    """An output-limit stop is deterministic: retrying the same budget only pays again."""
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "A long day of notes.")

    class TruncatingBatchDraftClient(FakeBatchDraftClient):
        def draft_from_batch(
            self,
            *,
            batch_context: dict[str, Any],
            user_hint: str | None = None,
        ) -> dict[str, Any]:
            self.calls.append({"batch_context": batch_context, "user_hint": user_hint})
            raise GraphDraftOutputTruncatedError("stopped at the output limit of 16 tokens")

    truncating_client = TruncatingBatchDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: truncating_client

    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    run = response.json()["data"]
    assert run["status"] == "failed"
    assert len(truncating_client.calls) == 1
    assert run["error_metadata"]["category"] == "output_truncated"
    assert run["error_metadata"]["attempts"] == 1
    assert "output limit" in run["error_metadata"]["message"]


def test_batch_retries_schema_invalid_patch_with_trusted_feedback(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Retry an invalid nested payload.")
    valid_patch = batch_patch(project_id)

    class RepairingBatchDraftClient(FakeBatchDraftClient):
        def draft_from_batch(
            self,
            *,
            batch_context: dict[str, Any],
            user_hint: str | None = None,
        ) -> dict[str, Any]:
            self.calls.append({"batch_context": batch_context, "user_hint": user_hint})
            if len(self.calls) == 1:
                invalid_patch = batch_patch(project_id)
                invalid_payload = json.loads(invalid_patch["operations"][0]["payload_json"])
                invalid_payload.pop("text")
                invalid_patch["operations"][0]["payload_json"] = json.dumps(invalid_payload)
                return invalid_patch
            return valid_patch

    repair_client = RepairingBatchDraftClient()
    client.app.state.graph_draft_client_factory = lambda settings: repair_client

    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    assert response.json()["data"]["status"] == "ready"
    assert len(repair_client.calls) == 2
    feedback = repair_client.calls[1]["batch_context"]["generation_retry_feedback"]
    assert feedback["attempt"] == 1
    assert "Operation payload failed API validation" in feedback["error"]
    assert "generation_retry_feedback" not in repair_client.calls[0]["batch_context"]


def test_empty_batch_window_skips_without_creating_change_set(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    project_id = create_project(client, admin_auth_headers)
    fake_client = FakeBatchDraftClient(batch_patch(project_id))
    client.app.state.graph_draft_client_factory = lambda settings: fake_client

    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    run = response.json()["data"]
    assert run["status"] == "skipped"
    assert run["change_set_id"] is None
    assert run["note_count"] == 0
    assert fake_client.calls == []
    with client.app.state.db_session_factory() as session:
        settings = session.scalar(
            select(GraphDraftBatchSettingsModel).where(
                GraphDraftBatchSettingsModel.project_id == project_id
            )
        )
    assert settings is not None
    assert settings.enabled is False


def test_failed_batch_redacts_provider_secret_from_persisted_metadata(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    api_key = "AIza" + ("0" * 35)
    project_id = create_project(client, admin_auth_headers)
    stage_note(client, admin_auth_headers, project_id, "Draft this staged note.")
    failing_client = FakeBatchDraftClient(
        fail_attempts=10,
        error=(
            f"quota exceeded for credential {api_key} at "
            f"https://provider.test/v1?key={api_key}&retry=true"
        ),
    )
    client.app.state.graph_draft_client_factory = lambda settings: failing_client

    response = client.post(
        "/batches/run-now",
        json={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 201
    run = response.json()["data"]
    assert run["status"] == "failed"
    assert run["error_metadata"]["category"] == "model_error"
    assert "quota exceeded" in run["error_metadata"]["message"]
    with client.app.state.db_session_factory() as session:
        persisted_run = session.get(GraphDraftBatchRunModel, run["run_id"])
        persisted_change_set = session.get(
            GraphChangeSetModel,
            run["change_set_id"],
        )
        assert persisted_run is not None
        assert persisted_change_set is not None
        persisted_messages = (
            str(persisted_run.error_metadata["message"]),
            str(persisted_change_set.error_metadata["message"]),
        )
    for message in persisted_messages:
        assert "quota exceeded" in message
        assert api_key not in message
        assert "?key=" not in message
