from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from lab_tracker import review_email_external_worker as worker
from lab_tracker.api import LabTrackerAPI
from lab_tracker.app_parts.middleware import system_auth_context
from lab_tracker.auth import AuthContext, Role
from lab_tracker.errors import ValidationError
from lab_tracker.models import ReviewEmailDeliveryStatus, utc_now
from lab_tracker.review_links import sign_review_link
from lab_tracker.services.review_email_service import (
    ReviewEmailService,
    normalize_review_email,
)
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.accounts import register_test_user
from tests.support.concurrent_edits import pending_update
from tests.support.drafts import stage_note
from tests.support.project_graph import create_project


class _BatchDraftClient:
    provider = "fake"
    model = "fake-review-email"

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id

    def draft_from_batch(self, **_kwargs):
        return {
            "summary": "Private summary that must not enter email.",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                {
                    "client_ref": "email-test-question",
                    "op": "create",
                    "entity_type": "question",
                    "semantic_type": "suggest_new_question",
                    "target_entity_id": None,
                    "payload_json": json.dumps(
                        {
                            "project_id": self.project_id,
                            "text": "Private proposed question",
                            "question_type": "descriptive",
                            "status": "staged",
                        }
                    ),
                    "rationale": "Private rationale",
                    "confidence": 0.8,
                    "source_refs": [],
                }
            ],
        }


def _admin_user_id(client: TestClient, headers: dict[str, str]) -> str:
    response = client.get("/auth/me", headers=headers)
    assert response.status_code == 200
    return response.json()["data"]["user_id"]


def _enable_review_email(client: TestClient) -> None:
    client.app.state.settings.review_email_enabled = True


def _project_and_note(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    project_response = client.post(
        "/projects",
        json={"name": "Review email project"},
        headers=headers,
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["data"]["project_id"]
    note_response = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "Private staged observation",
            "status": "staged",
        },
        headers=headers,
    )
    assert note_response.status_code == 201
    return project_id, note_response.json()["data"]["note_id"]


def _configure_email(
    client: TestClient,
    headers: dict[str, str],
    *,
    project_id: str,
    user_id: str,
    email: str = "reviewer@example.org",
) -> None:
    response = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={
            "enabled": True,
            "cadence_minutes": 1440,
            "run_at_local_time": "17:00",
            "timezone_name": "America/New_York",
            "email_notifications_enabled": True,
            "notification_email": email,
        },
        headers=headers,
    )
    assert response.status_code == 200
    settings = response.json()["data"]
    assert settings["user_id"] == user_id
    assert settings["notification_email"] == email
    assert settings["notification_email_confirmed_at"] is not None


def test_assigned_ready_batch_enqueues_one_contentless_delivery(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_review_email(client)
    user_id = _admin_user_id(client, admin_auth_headers)
    project_id, _note_id = _project_and_note(client, admin_auth_headers)
    _configure_email(
        client,
        admin_auth_headers,
        project_id=project_id,
        user_id=user_id,
    )

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        run = api.run_graph_draft_batch_for_project(
            UUID(project_id),
            draft_client=_BatchDraftClient(project_id),
            actor=AuthContext(user_id=UUID(user_id), role=Role.ADMIN),
            review_assignee=user_id,
            review_assignee_user_id=UUID(user_id),
        )
        assert run.change_set_id is not None
        deliveries = api.review_emails.list()
        assert len(deliveries) == 1
        delivery = deliveries[0]
        assert delivery.change_set_id == run.change_set_id
        assert delivery.destination_email == "reviewer@example.org"
        assert delivery.status == ReviewEmailDeliveryStatus.PENDING

        change_set = api.get_graph_change_set(run.change_set_id)
        api.review_emails.enqueue_ready_review(change_set)
        assert len(api.review_emails.list()) == 1

        serialized = delivery.model_dump_json()
        assert "Private" not in serialized
        assert project_id not in serialized


def test_disabled_preference_does_not_enqueue(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_review_email(client)
    user_id = _admin_user_id(client, admin_auth_headers)
    project_id, _note_id = _project_and_note(client, admin_auth_headers)

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        api.run_graph_draft_batch_for_project(
            UUID(project_id),
            draft_client=_BatchDraftClient(project_id),
            actor=AuthContext(user_id=UUID(user_id), role=Role.ADMIN),
            review_assignee=user_id,
            review_assignee_user_id=UUID(user_id),
        )
        assert api.review_emails.list() == []


def test_non_graph_test_alert_can_be_claimed_and_accepted(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_review_email(client)
    response = client.post(
        "/review-email/test",
        json={"destination_email": "Test.User@Example.ORG"},
        headers=admin_auth_headers,
    )
    assert response.status_code == 201
    payload = response.json()["data"]
    assert payload["change_set_id"] is None
    assert payload["event_type"] == "test"
    assert payload["destination_email"] == "Test.User@example.org"

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        claimed = api.review_emails.claim_next(lease_seconds=60)
        assert claimed is not None
        assert claimed.attempt_count == 1
        assert claimed.claim_token is not None
        accepted = api.review_emails.mark_accepted(
            claimed.delivery_id,
            claim_token=claimed.claim_token,
            provider_message_id="<provider-message-id>",
        )
        assert accepted.status == ReviewEmailDeliveryStatus.ACCEPTED
        assert accepted.accepted_at is not None


@pytest.fixture
def external_mail(client):
    _enable_review_email(client)
    settings = client.app.state.settings
    settings.review_email_transport = "external"
    settings.base_url = "https://reviews.example.test"
    return settings


@pytest.fixture
def pending_review(client, admin_auth_headers, external_mail):
    user_id = _admin_user_id(client, admin_auth_headers)
    project_id, _note_id = _project_and_note(client, admin_auth_headers)
    _configure_email(
        client,
        admin_auth_headers,
        project_id=project_id,
        user_id=user_id,
    )
    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        run = api.run_graph_draft_batch_for_project(
            UUID(project_id),
            draft_client=_BatchDraftClient(project_id),
            actor=system_auth_context(),
            review_assignee=user_id,
            review_assignee_user_id=UUID(user_id),
        )
        [delivery] = api.review_emails.list()
        assert delivery.change_set_id == run.change_set_id
        assert delivery.status == ReviewEmailDeliveryStatus.PENDING
    return project_id, run.change_set_id


def test_link_in_delivered_message_opens_the_assigned_review_after_sign_in(
    client, admin_auth_headers, pending_review
):
    _, change_id = pending_review
    delivery = worker.claim(client.app.state.settings)["delivery"]
    assert delivery["to"] == "reviewer@example.org"
    assert "Private" not in delivery["text_content"]
    [url] = re.findall(r"https://[^\s<>]+", delivery["text_content"])
    link = urlsplit(url)
    assert link.netloc == "reviews.example.test"
    response = client.get(link.path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == f"/app/batches/{change_id}"
    batch = f"/batches/{change_id}"
    assert client.get(batch).status_code == 401
    saved = client.get(batch, headers=admin_auth_headers)
    assert saved.status_code == 200
    assert saved.json()["data"]["change_set_id"] == str(change_id)


@pytest.mark.parametrize(
    "edit", [{"notification_email": "new@example.org"}, {"email_notifications_enabled": False}]
)
def test_worker_skips_obsolete_address_and_delivers_next_message(
    client, admin_auth_headers, pending_review, edit
):
    project, _ = pending_review
    response = client.patch(
        f"/projects/{project}/graph-draft-batch-settings", headers=admin_auth_headers, json=edit
    )
    assert response.status_code == 200
    assert edit.items() <= response.json()["data"].items()
    settings = client.app.state.settings
    worker.enqueue_test(settings, destination_email="second@example.org")
    assert worker.claim(settings)["delivery"]["to"] == "second@example.org"
    assert worker.claim(settings)["delivery"] is None


def test_worker_skips_submitted_review_and_delivers_next_message(
    client, admin_auth_headers, pending_review, external_mail
):
    _, change_id = pending_review
    path = f"/graph-drafts/{change_id}"
    accepted = client.post(path + "/accept-all", headers=admin_auth_headers)
    assert accepted.status_code == 200, accepted.text
    submitted = client.post(path + "/submit", headers=admin_auth_headers)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["data"]["status"] == "submitted"

    worker.enqueue_test(external_mail, destination_email="next@example.org")
    assert worker.claim(external_mail)["delivery"]["to"] == "next@example.org"
    assert worker.claim(external_mail)["delivery"] is None
    deliveries = client.get("/review-email/deliveries", headers=admin_auth_headers)
    assert deliveries.status_code == 200, deliveries.text
    assert {row["destination_email"]: row["status"] for row in deliveries.json()["data"]} == {
        "reviewer@example.org": "failed",
        "next@example.org": "sending",
    }


def _queue_review(client, headers, project_id, email):
    _configure_email(
        client, headers, project_id=project_id, user_id=_admin_user_id(client, headers), email=email
    )
    client.app.state.graph_draft_client_factory = lambda _: _BatchDraftClient(project_id)
    run = client.post("/batches/run-now", json={"project_id": project_id}, headers=headers)
    assert run.status_code == 201, run.text
    assert run.json()["data"]["status"] == "ready"
    return run.json()["data"]["change_set_id"]


def test_each_review_reaches_its_own_project_address_and_link(
    client, admin_auth_headers, external_mail
):
    expected = {}
    for email in ("field@example.org", "bench@example.org"):
        project_id, _ = _project_and_note(client, admin_auth_headers)
        change_id = _queue_review(client, admin_auth_headers, project_id, email)
        expected[email] = f"/app/batches/{change_id}"

    received = {}
    for _ in range(2):
        delivery = worker.claim(external_mail)["delivery"]
        assert delivery is not None
        [url] = re.findall(r"https://[^\s<>]+", delivery["text_content"])
        link = client.get(urlsplit(url).path, follow_redirects=False)
        assert link.status_code == 302
        received[delivery["to"]] = link.headers["location"]
    assert received == expected
    assert worker.claim(external_mail)["delivery"] is None


def test_worker_skips_review_after_access_ends_and_delivers_next_message(
    client, admin_auth_headers, external_mail
):
    reviewer = register_test_user(client, role=Role.EDITOR)
    project_id = create_project(client, admin_auth_headers)
    members = f"/projects/{project_id}/members"
    added = client.post(
        members,
        json={"user_id": reviewer.user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert added.status_code == 201, added.text
    stage_note(client, reviewer.headers, project_id, "Ready for review")
    change_id = _queue_review(client, reviewer.headers, project_id, "departing@example.org")
    batch = f"/batches/{change_id}"
    assert client.get(batch, headers=reviewer.headers).status_code == 200
    deliveries = "/review-email/deliveries"
    [queued] = client.get(deliveries, headers=admin_auth_headers).json()["data"]
    assert queued["destination_email"] == "departing@example.org"

    export = client.post(f"/record-exports/users/{reviewer.user_id}", headers=admin_auth_headers)
    assert export.status_code == 200
    removed = client.delete(f"{members}/{reviewer.user_id}", headers=admin_auth_headers)
    assert removed.status_code == 200
    assert client.get(batch, headers=reviewer.headers).status_code == 404

    worker.enqueue_test(external_mail, destination_email="next@example.org")
    assert worker.claim(external_mail)["delivery"]["to"] == "next@example.org"
    assert worker.claim(external_mail)["delivery"] is None
    statuses = {
        item["destination_email"]: item["status"]
        for item in client.get(deliveries, headers=admin_auth_headers).json()["data"]
    }
    assert statuses == {"departing@example.org": "failed", "next@example.org": "sending"}


@contextmanager
def _mailbox(client):
    with client.app.state.db_session_factory() as session:
        yield LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        ).review_emails


def test_only_the_current_worker_can_acknowledge_a_reassigned_delivery(client):
    _enable_review_email(client)
    with _mailbox(client) as mailbox:
        item = mailbox.enqueue_test("first@example.org")
        now = utc_now()
        first = mailbox.claim_next(now=now, lease_seconds=60)
    with _mailbox(client) as mailbox:
        replacement = mailbox.claim_next(now=now + timedelta(seconds=61))
        assert first.delivery_id == replacement.delivery_id == item.delivery_id
        assert first.claim_token != replacement.claim_token

    settings = client.app.state.settings
    with pytest.raises(ValidationError):
        worker.mark_accepted(
            settings, delivery_id=item.delivery_id, claim_token=first.claim_token,
            provider_message_id="late",
        )
    worker.mark_accepted(
        settings, delivery_id=item.delivery_id, claim_token=replacement.claim_token,
        provider_message_id="current",
    )
    with _mailbox(client) as mailbox:
        accepted = mailbox.get(item.delivery_id)
        assert accepted.status == ReviewEmailDeliveryStatus.ACCEPTED
        assert accepted.provider_message_id == "current"
        assert mailbox.claim_next(now=now + timedelta(days=1)) is None


@pytest.mark.parametrize("old_result", ["failure", "acceptance", "cancellation"])
def test_late_worker_cannot_overwrite_an_accepted_delivery(client, old_result):
    _enable_review_email(client)
    with _mailbox(client) as mailbox:
        item = mailbox.enqueue_test("review@example.org")
        now = utc_now()
        first = mailbox.claim_next(now=now, lease_seconds=60)

    def report():
        with _mailbox(client) as mailbox:
            token = first.claim_token
            if old_result == "acceptance":
                return mailbox.mark_accepted(
                    item.delivery_id, claim_token=token, provider_message_id="old"
                )
            if old_result == "cancellation":
                return mailbox.cancel(item.delivery_id, claim_token=token, reason="old")
            return mailbox.mark_failed(
                item.delivery_id, claim_token=token, retryable=True, error_message="temporary"
            )

    with (
        pending_update(client.app.state.db_engine, "review_email_outbox", report) as delayed,
        _mailbox(client) as mailbox,
    ):
        current = mailbox.claim_next(now=now + timedelta(seconds=61))
        assert current.claim_token != first.claim_token
        mailbox.mark_accepted(
            item.delivery_id, claim_token=current.claim_token, provider_message_id="delivered"
        )

    with pytest.raises(ValidationError, match="lease"):
        delayed.result()
    with _mailbox(client) as mailbox:
        accepted = mailbox.get(item.delivery_id)
        assert accepted.status == ReviewEmailDeliveryStatus.ACCEPTED
        assert accepted.provider_message_id == "delivered"
        assert accepted.attempt_count == 2
        assert mailbox.claim_next(now=now + timedelta(days=1)) is None


def test_worker_retries_temporary_failure_but_stops_after_permanent_failure(client):
    _enable_review_email(client)
    settings = client.app.state.settings
    with _mailbox(client) as mailbox:
        item = mailbox.enqueue_test("first@example.org")
        now = utc_now()
        first = mailbox.claim_next(now=now)
    worker.mark_failed(
        settings, delivery_id=item.delivery_id, claim_token=first.claim_token,
        retryable=True, error_code="temporary_rejection",
    )
    with _mailbox(client) as mailbox:
        assert mailbox.claim_next() is None
        retry = mailbox.claim_next(now=now + timedelta(hours=1))
        assert retry is not None and retry.delivery_id == item.delivery_id
        assert retry.destination_email == item.destination_email
    worker.mark_failed(
        settings, delivery_id=item.delivery_id, claim_token=retry.claim_token,
        retryable=False, error_code="permanent_rejection",
    )
    with _mailbox(client) as mailbox:
        assert mailbox.claim_next(now=now + timedelta(days=1)) is None
        assert mailbox.get(item.delivery_id).status == ReviewEmailDeliveryStatus.FAILED


def test_globally_disabled_review_email_cannot_opt_in_enqueue_or_claim(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    user_id = _admin_user_id(client, admin_auth_headers)
    project_id, _note_id = _project_and_note(client, admin_auth_headers)

    # Personal Daily Review settings resolve the authenticated user, and the
    # update route rejects an explicit user_id outright, so the capability gate
    # is only reachable when the caller omits it.
    current = client.get(
        f"/projects/{project_id}/graph-draft-batch-settings",
        headers=admin_auth_headers,
    )
    assert current.status_code == 200
    assert current.json()["data"]["review_email_available"] is False

    opt_in = client.patch(
        f"/projects/{project_id}/graph-draft-batch-settings",
        json={
            "email_notifications_enabled": True,
            "notification_email": "reviewer@example.org",
        },
        headers=admin_auth_headers,
    )
    assert opt_in.status_code == 422
    assert "not enabled" in opt_in.json()["error"]["message"].lower()

    test_alert = client.post(
        "/review-email/test",
        json={"destination_email": "reviewer@example.org"},
        headers=admin_auth_headers,
    )
    assert test_alert.status_code == 422

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            raw_storage=client.app.state.raw_note_storage,
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        run = api.run_graph_draft_batch_for_project(
            UUID(project_id),
            draft_client=_BatchDraftClient(project_id),
            actor=AuthContext(user_id=UUID(user_id), role=Role.ADMIN),
            review_assignee=user_id,
            review_assignee_user_id=UUID(user_id),
        )
        assert run.change_set_id is not None
        assert api.review_emails.list() == []
        assert api.review_emails.claim_next(lease_seconds=60) is None
        with pytest.raises(ValidationError, match="not enabled"):
            api.review_emails.enqueue_test(
                "reviewer@example.org",
                recipient_user_id=UUID(user_id),
            )

        client.app.state.settings.review_email_enabled = True
        enabled_api = LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        pending = enabled_api.review_emails.enqueue_test(
            "stale@example.org",
            recipient_user_id=UUID(user_id),
        )
        client.app.state.settings.review_email_enabled = False
        disabled_api = LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        assert disabled_api.review_emails.claim_next(lease_seconds=60) is None
        assert disabled_api.review_emails.get(pending.delivery_id).status == (
            ReviewEmailDeliveryStatus.PENDING
        )


def test_temporary_failures_stop_after_the_last_attempt(client, admin_auth_headers, external_mail):
    external_mail.review_email_max_attempts = 2
    with _mailbox(client) as mailbox:
        item = mailbox.enqueue_test("retry@example.org")
    now = utc_now()
    for attempt in range(2):
        with _mailbox(client) as mailbox:
            claimed = mailbox.claim_next(now=now + timedelta(hours=attempt))
            assert claimed is not None and claimed.delivery_id == item.delivery_id
        worker.mark_failed(
            external_mail,
            delivery_id=item.delivery_id,
            claim_token=claimed.claim_token,
            retryable=True,
            error_code="temporary_rejection",
        )
    [row] = client.get("/review-email/deliveries", headers=admin_auth_headers).json()["data"]
    assert (row["status"], row["attempt_count"], row["next_attempt_at"]) == ("failed", 2, None)
    with _mailbox(client) as mailbox:
        assert mailbox.claim_next(now=now + timedelta(days=1)) is None


def test_pending_review_retry_respects_an_opt_out_between_attempts(
    client, admin_auth_headers, pending_review
):
    project, _ = pending_review
    with _mailbox(client) as mailbox:
        now = utc_now()
        first = mailbox.claim_next(now=now)
        assert first.destination_email == "reviewer@example.org"
        mailbox.mark_failed(
            first.delivery_id,
            claim_token=first.claim_token,
            error_message="temporary",
            retryable=True,
            failed_at=now,
        )

    response = client.patch(
        f"/projects/{project}/graph-draft-batch-settings",
        headers=admin_auth_headers,
        json={"email_notifications_enabled": False},
    )
    assert response.status_code == 200
    assert not response.json()["data"]["email_notifications_enabled"]

    with _mailbox(client) as mailbox:
        assert mailbox.claim_next(now=now + timedelta(hours=1)) is None
        assert mailbox.get(first.delivery_id).status == ReviewEmailDeliveryStatus.FAILED
        other = mailbox.enqueue_test("next@example.org")
        assert mailbox.claim_next().delivery_id == other.delivery_id


def test_lower_attempt_limit_leaves_a_running_delivery_active(client, external_mail):
    external_mail.review_email_max_attempts = 3
    with _mailbox(client) as mailbox:
        item = mailbox.enqueue_test("first@example.org")
        now = utc_now()
        first = mailbox.claim_next(now=now, lease_seconds=60)
    external_mail.review_email_max_attempts = 1
    with _mailbox(client) as mailbox:
        assert mailbox.claim_next(now=now + timedelta(seconds=15)) is None
    worker.mark_accepted(
        external_mail,
        delivery_id=item.delivery_id,
        claim_token=first.claim_token,
        provider_message_id="sent",
    )
    with _mailbox(client) as mailbox:
        receipt = mailbox.get(item.delivery_id)
        assert receipt.status == ReviewEmailDeliveryStatus.ACCEPTED
        assert receipt.provider_message_id == "sent"
        assert mailbox.claim_next(now=now + timedelta(days=1)) is None


def test_lower_attempt_limit_covers_old_retries_and_new_mail(
    client, admin_auth_headers, external_mail
):
    external_mail.review_email_max_attempts = 3
    with _mailbox(client) as mailbox:
        old = mailbox.enqueue_test("old@example.org")
        now = utc_now()
        first = mailbox.claim_next(now=now)
        retry = mailbox.mark_failed(
            old.delivery_id,
            claim_token=first.claim_token,
            retryable=True,
            error_message="temporary",
            failed_at=now,
        )
        assert retry.status == ReviewEmailDeliveryStatus.RETRYABLE

    external_mail.review_email_max_attempts = 1
    with _mailbox(client) as mailbox:
        new = mailbox.enqueue_test("new@example.org")
        claimed = mailbox.claim_next(now=now + timedelta(hours=1))
        assert claimed is not None and claimed.delivery_id == new.delivery_id
        mailbox.mark_failed(
            new.delivery_id,
            claim_token=claimed.claim_token,
            retryable=True,
            error_message="temporary",
        )
        assert mailbox.claim_next(now=now + timedelta(days=1)) is None

    rows = client.get("/review-email/deliveries", headers=admin_auth_headers).json()["data"]
    assert {row["delivery_id"] for row in rows} == {str(old.delivery_id), str(new.delivery_id)}
    for row in rows:
        assert (row["status"], row["attempt_count"], row["next_attempt_at"]) == ("failed", 1, None)


def test_expired_leases_count_as_attempts_and_dead_letter_at_max_attempts(
    client: TestClient,
) -> None:
    """A worker that dies after every claim must not re-lease a delivery forever."""
    _enable_review_email(client)
    client.app.state.settings.review_email_max_attempts = 2
    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        assert api.review_emails.max_attempts == 2
        delivery = api.review_emails.enqueue_test("poison@example.org")
        start = utc_now()

        first = api.review_emails.claim_next(lease_seconds=60, now=start)
        second = api.review_emails.claim_next(
            lease_seconds=60, now=start + timedelta(seconds=61)
        )
        third = api.review_emails.claim_next(
            lease_seconds=60, now=start + timedelta(seconds=122)
        )

        assert first is not None and first.attempt_count == 1
        assert second is not None and second.attempt_count == 2
        assert third is None
        dead = api.review_emails.get(delivery.delivery_id)
        assert dead.status == ReviewEmailDeliveryStatus.FAILED
        assert dead.attempt_count == 2
        assert dead.claim_token is None
        assert dead.lease_expires_at is None
        assert dead.next_attempt_at is None
        assert "lease expired" in (dead.last_error or "").lower()
        assert (
            api.review_emails.claim_next(lease_seconds=60, now=start + timedelta(hours=1))
            is None
        )


def test_dead_lettering_is_logged_and_idle_polls_do_not_write(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An idle claim is a read; a dead-lettered delivery is named in a warning."""
    _enable_review_email(client)
    client.app.state.settings.review_email_max_attempts = 1
    engine = client.app.state.db_engine
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        event.listen(engine, "before_cursor_execute", record)
        try:
            assert api.review_emails.claim_next(lease_seconds=60, now=utc_now()) is None
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert "UPDATE" not in statements

        delivery = api.review_emails.enqueue_test("poison@example.org")
        start = utc_now()
        assert api.review_emails.claim_next(lease_seconds=60, now=start) is not None
        with caplog.at_level(logging.WARNING, logger="lab_tracker.services.review_email_service"):
            assert (
                api.review_emails.claim_next(lease_seconds=60, now=start + timedelta(seconds=61))
                is None
            )

        dead = api.review_emails.get(delivery.delivery_id)
        assert dead.status == ReviewEmailDeliveryStatus.FAILED

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(delivery.delivery_id) in r.getMessage() for r in warnings)


def _unbound_review_link(client: TestClient) -> str:
    return sign_review_link(
        client.app.state.settings.auth_secret_key,
        uuid4(),
        recipient_user_id=uuid4(),
        delivery_id=uuid4(),
    )


def test_review_link_redirects_invalid_or_unknown_links_to_app_root(
    client: TestClient,
) -> None:
    tampered = client.get("/r/not-a-valid-token", follow_redirects=False)
    unknown_delivery = client.get(
        f"/r/{_unbound_review_link(client)}",
        follow_redirects=False,
    )

    for response in (tampered, unknown_delivery):
        assert response.status_code == 302
        assert response.headers["location"] == "/app/"


def test_review_link_surfaces_backend_failures_instead_of_redirecting(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Anti-enumeration only needs a uniform answer for bad tokens and missing
    # deliveries; a database outage must fail loudly, not look like a bad link.
    def _database_down(_self, _delivery_id):
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    monkeypatch.setattr(ReviewEmailService, "get", _database_down)
    failing_client = TestClient(client.app, raise_server_exceptions=False)

    response = failing_client.get(
        f"/r/{_unbound_review_link(client)}",
        follow_redirects=False,
    )

    assert response.status_code == 500
    assert "location" not in response.headers


def test_delivery_pages_list_each_message_once(client, admin_auth_headers):
    _enable_review_email(client)
    expected = set()
    for address in ("first@example.org", "second@example.org"):
        sent = client.post(
            "/review-email/test", json={"destination_email": address}, headers=admin_auth_headers
        )
        assert sent.status_code == 201
        expected.add(sent.json()["data"]["delivery_id"])
    path = "/review-email/deliveries"
    ids = [
        row["delivery_id"] for row in client.get(path, headers=admin_auth_headers).json()["data"]
    ]
    assert len(ids) == 2 and set(ids) == expected
    for offset in range(3):
        page = client.get(
            path, headers=admin_auth_headers, params={"offset": offset, "limit": 1}
        ).json()
        assert page["meta"]["total"] == 2
        assert [row["delivery_id"] for row in page["data"]] == ids[offset : offset + 1]


def test_admin_delivery_responses_do_not_expose_the_claim_token(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_review_email(client)
    response = client.post(
        "/review-email/test",
        json={"destination_email": "lease@example.org"},
        headers=admin_auth_headers,
    )
    assert response.status_code == 201
    assert "claim_token" not in response.json()["data"]

    with client.app.state.db_session_factory() as session:
        api = LabTrackerAPI(
            repository=SQLAlchemyLabTrackerRepository(session),
            settings=client.app.state.settings,
        )
        claimed = api.review_emails.claim_next(lease_seconds=60)
        assert claimed is not None
        assert claimed.claim_token is not None
        live_token = str(claimed.claim_token)

    listing = client.get("/review-email/deliveries", headers=admin_auth_headers)
    assert listing.status_code == 200
    items = listing.json()["data"]
    assert [item["status"] for item in items] == ["sending"]
    assert "claim_token" not in items[0]
    assert live_token not in listing.text


def test_test_email_with_unknown_recipient_user_is_rejected(
    client: TestClient,
    admin_auth_headers: dict[str, str],
) -> None:
    _enable_review_email(client)
    response = client.post(
        "/review-email/test",
        json={
            "destination_email": "nobody@example.org",
            "recipient_user_id": "00000000-0000-4000-8000-000000000001",
        },
        headers=admin_auth_headers,
    )
    assert response.status_code == 422
    assert "recipient_user_id" in response.text

    listing = client.get("/review-email/deliveries", headers=admin_auth_headers)
    assert listing.status_code == 200
    assert listing.json()["data"] == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Test.User@Example.ORG", "Test.User@example.org"),
        ('"ab"@Example.org', "ab@example.org"),
        ('"a b"@Example.org', '"a b"@example.org'),
        ('"a\\"b"@example.org', '"a\\"b"@example.org'),
        ('".ab"@example.org', '".ab"@example.org'),
        ('"a."@example.org', '"a."@example.org'),
        ('"a..b"@example.org', '"a..b"@example.org'),
    ],
)
def test_normalize_review_email_is_idempotent(raw: str, expected: str) -> None:
    normalized = normalize_review_email(raw)

    assert normalized == expected
    assert normalize_review_email(normalized) == normalized
