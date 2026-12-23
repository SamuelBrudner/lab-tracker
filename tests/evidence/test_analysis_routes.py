from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient

from lab_tracker.auth import Role
from lab_tracker.db_models import AnalysisModel
from tests.support.accounts import register_test_user


def test_list_analyses_supports_recent_first_bounded_order(client: TestClient):
    headers = register_test_user(client, role=Role.ADMIN).headers
    project_id = client.post(
        "/projects",
        json={"name": "Recent analyses"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which analyses are recent?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "kind": "entity",
                        "source_system": "s3",
                        "uri": "s3://lab-tracker/recent-analyses/manifest.json",
                        "content_hash": "sha256:recent-analyses",
                    }
                ]
            },
        },
        headers=headers,
    )
    assert dataset.status_code == 201
    dataset_id = dataset.json()["data"]["dataset_id"]

    analysis_ids: list[str] = []
    for index in range(6):
        analysis = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": f"method-{index}",
                "code_version": "v1",
                "status": "committed",
            },
            headers=headers,
        )
        assert analysis.status_code == 201
        analysis_ids.append(analysis.json()["data"]["analysis_id"])

    base_created_at = datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc)
    with client.app.state.db_session_factory() as session:
        for index, analysis_id in enumerate(analysis_ids):
            row = session.get(AnalysisModel, analysis_id)
            assert row is not None
            row.created_at = base_created_at + timedelta(minutes=index)
            row.updated_at = row.created_at
        session.commit()

    response = client.get(
        "/analyses",
        params={
            "project_id": project_id,
            "status": "committed",
            "limit": 3,
            "recent_first": "true",
        },
        headers=headers,
    )

    assert response.status_code == 200
    payload = response.json()
    assert [item["analysis_id"] for item in payload["data"]] == list(reversed(analysis_ids[-3:]))
    assert payload["meta"]["limit"] == 3
    assert payload["meta"]["total"] == 6


def test_list_analyses_supports_time_window_for_progress_reports(client: TestClient):
    """A 'since last July' window returns only in-range committed analyses.

    This is the retrieval backbone of the progress-report use case: pull the
    advances committed within a window so an assistant can synthesize them.
    """

    headers = register_test_user(client, role=Role.ADMIN).headers
    project_id = client.post(
        "/projects",
        json={"name": "Windowed analyses"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which analyses fall in the window?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {
                "external_artifacts": [
                    {
                        "kind": "entity",
                        "source_system": "s3",
                        "uri": "s3://lab-tracker/windowed/manifest.json",
                        "content_hash": "sha256:windowed",
                    }
                ]
            },
        },
        headers=headers,
    ).json()["data"]["dataset_id"]

    def create(status: str) -> dict:
        response = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": f"method-{uuid4()}",
                "code_version": "v1",
                "status": status,
            },
            headers=headers,
        )
        assert response.status_code == 201
        return response.json()["data"]

    def window(**bounds: str) -> list[str]:
        response = client.get(
            "/analyses",
            params={
                "project_id": project_id,
                "status": "committed",
                "recent_first": True,
                **bounds,
            },
            headers=headers,
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["meta"]["total"] == len(payload["data"])
        return [item["analysis_id"] for item in payload["data"]]

    earlier = create("committed")
    staged = create("staged")
    assert staged["committed_at"] is None
    path = "/analyses/" + staged["analysis_id"]
    result = client.post(f"{path}/commit", json={}, headers=headers)
    assert result.status_code == 200
    cutoff = result.json()["data"]["analysis"]["committed_at"]
    later = create("staged")
    updated = client.patch(
        "/analyses/" + later["analysis_id"], json={"status": "committed"}, headers=headers
    )
    assert updated.status_code == 200
    end = updated.json()["data"]["committed_at"]

    # A repeated commit must not move the original into another reporting period.
    retry = client.post(f"{path}/commit", json={}, headers=headers)
    assert retry.status_code == 200
    assert window(since=cutoff) == [later["analysis_id"], staged["analysis_id"]]
    assert window(until=cutoff) == [earlier["analysis_id"]]
    assert window(since=cutoff, until=end) == [staged["analysis_id"]]


def test_analysis_create_rejects_unknown_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Analysis audit"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can analysis authorship be spoofed?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    dataset_id = client.post(
        "/datasets",
        json={"project_id": project_id, "primary_question_id": question_id},
        headers=headers,
    ).json()["data"]["dataset_id"]

    analysis_response = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-1",
            "code_version": "v1",
            "executed_by": "spoofed-user",
        },
        headers=headers,
    )
    assert analysis_response.status_code == 422
