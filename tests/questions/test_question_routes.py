from __future__ import annotations

from fastapi.testclient import TestClient


def test_question_list_paginates_beyond_200_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Pagination Project"},
        headers=headers,
    ).json()["data"]["project_id"]

    for index in range(205):
        response = client.post(
            "/questions",
            json={
                "project_id": project_id,
                "text": f"Paginated question {index}",
                "question_type": "descriptive",
            },
            headers=headers,
        )
        assert response.status_code == 201

    page = client.get(
        "/questions",
        params={"project_id": project_id, "limit": 200, "offset": 200},
        headers=headers,
    )
    assert page.status_code == 200
    payload = page.json()
    assert payload["meta"] == {"limit": 200, "offset": 200, "total": 205}
    assert len(payload["data"]) == 5


def test_question_routes_store_and_filter_hierarchy(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Question hierarchy"},
        headers=headers,
    ).json()["data"]["project_id"]
    other_project_id = client.post(
        "/projects",
        json={"name": "Other hierarchy project"},
        headers=headers,
    ).json()["data"]["project_id"]

    root_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "What motivates this experiment?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    child_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which atomic behavior changes?",
            "question_type": "hypothesis_driven",
            "parent_question_ids": [root_id],
        },
        headers=headers,
    )
    assert child_response.status_code == 201
    child_payload = child_response.json()["data"]
    child_id = child_payload["question_id"]
    assert child_payload["parent_question_ids"] == [root_id]

    grandchild_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Which control explains the change?",
            "question_type": "method_dev",
            "parent_question_ids": [child_id],
        },
        headers=headers,
    ).json()["data"]["question_id"]

    direct_children = client.get(
        "/questions",
        params={"project_id": project_id, "parent_question_id": root_id},
        headers=headers,
    )
    assert direct_children.status_code == 200
    assert {row["question_id"] for row in direct_children.json()["data"]} == {child_id}

    descendants = client.get(
        "/questions",
        params={"project_id": project_id, "ancestor_question_id": root_id},
        headers=headers,
    )
    assert descendants.status_code == 200
    assert {row["question_id"] for row in descendants.json()["data"]} == {child_id, grandchild_id}

    other_question_id = client.post(
        "/questions",
        json={
            "project_id": other_project_id,
            "text": "A question from another project",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    cross_project_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Should cross-project parents fail?",
            "question_type": "other",
            "parent_question_ids": [other_question_id],
        },
        headers=headers,
    )
    assert cross_project_response.status_code == 422

    cycle_response = client.patch(
        f"/questions/{root_id}",
        json={"parent_question_ids": [grandchild_id]},
        headers=headers,
    )
    assert cycle_response.status_code == 422
