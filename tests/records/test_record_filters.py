from __future__ import annotations

from fastapi.testclient import TestClient

from lab_tracker.auth import Role
from tests.support.accounts import register_test_user


def test_list_routes_filter_records_by_creator(client: TestClient):
    owner = register_test_user(client, role=Role.ADMIN)
    owner_headers, owner_id = owner.headers, owner.user_id
    other = register_test_user(client, role=Role.ADMIN)
    other_headers, other_id = other.headers, other.user_id

    project_response = client.post(
        "/projects",
        json={"name": "Creator filter"},
        headers=owner_headers,
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["data"]["project_id"]

    def create_bundle(headers: dict[str, str], label: str) -> dict[str, str]:
        question_response = client.post(
            "/questions",
            json={
                "project_id": project_id,
                "text": f"{label} question",
                "question_type": "descriptive",
            },
            headers=headers,
        )
        assert question_response.status_code == 201
        question_id = question_response.json()["data"]["question_id"]

        dataset_response = client.post(
            "/datasets",
            json={"project_id": project_id, "primary_question_id": question_id},
            headers=headers,
        )
        assert dataset_response.status_code == 201
        dataset_id = dataset_response.json()["data"]["dataset_id"]

        note_response = client.post(
            "/notes",
            json={"project_id": project_id, "raw_content": f"{label} note"},
            headers=headers,
        )
        assert note_response.status_code == 201
        note_id = note_response.json()["data"]["note_id"]

        analysis_response = client.post(
            "/analyses",
            json={
                "project_id": project_id,
                "dataset_ids": [dataset_id],
                "method_hash": f"{label}-method",
                "code_version": f"{label}-code",
            },
            headers=headers,
        )
        assert analysis_response.status_code == 201
        analysis_id = analysis_response.json()["data"]["analysis_id"]

        claim_response = client.post(
            "/claims",
            json={
                "project_id": project_id,
                "statement": f"{label} claim",
                "confidence": 0.9,
                "supported_by_dataset_ids": [dataset_id],
                "supported_by_analysis_ids": [analysis_id],
            },
            headers=headers,
        )
        assert claim_response.status_code == 201
        claim_id = claim_response.json()["data"]["claim_id"]

        return {
            "question_id": question_id,
            "dataset_id": dataset_id,
            "note_id": note_id,
            "analysis_id": analysis_id,
            "claim_id": claim_id,
        }

    expected = create_bundle(owner_headers, "owner")
    other = create_bundle(other_headers, "other")
    # A collaborator citing the owner's evidence is still the author of their claim.
    linked = client.patch(
        f"/claims/{other['claim_id']}",
        json={
            "supported_by_dataset_ids": [expected["dataset_id"]],
            "supported_by_analysis_ids": [expected["analysis_id"]],
        },
        headers=other_headers,
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["data"]["created_by_user_id"] == other_id
    written = client.get(
        "/claims",
        params={"project_id": project_id, "created_by": other_id},
        headers=owner_headers,
    )
    assert [row["claim_id"] for row in written.json()["data"]] == [other["claim_id"]]

    endpoint_ids = {
        "/questions": "question_id",
        "/datasets": "dataset_id",
        "/notes": "note_id",
        "/analyses": "analysis_id",
        "/claims": "claim_id",
    }
    for endpoint, id_key in endpoint_ids.items():
        response = client.get(
            endpoint,
            params={"project_id": project_id, "created_by": owner_id},
            headers=owner_headers,
        )
        assert response.status_code == 200
        assert [item[id_key] for item in response.json()["data"]] == [expected[id_key]]
        assert response.json()["meta"]["total"] == 1


def test_list_routes_reject_non_uuid_created_by_filter_as_validation_error(app) -> None:
    endpoints = (
        "/questions",
        "/datasets",
        "/notes",
        "/sessions",
        "/analyses",
        "/claims",
        "/visualizations",
        "/exploration-nodes",
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = register_test_user(client, role=Role.ADMIN).headers
        for endpoint in endpoints:
            for bad_value in ("alice", "me", "not-a-uuid"):
                response = client.get(
                    endpoint,
                    params={"created_by": bad_value},
                    headers=headers,
                )
                assert response.status_code == 422, (endpoint, bad_value, response.text)
                assert response.json()["error"]["code"] == "request_validation_error"
