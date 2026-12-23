"""Per-person and time-window retrieval for meeting briefings."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.support.accounts import register_test_user

FAR_PAST = "2000-01-01T00:00:00+00:00"
FAR_FUTURE = "2999-01-01T00:00:00+00:00"


def _create(client: TestClient, headers: dict[str, str], path: str, **fields: object) -> dict:
    response = client.post(path, json=fields, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _briefing_project(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    project = _create(client, headers, "/projects", name="Briefing project")
    question = _create(
        client,
        headers,
        "/questions",
        project_id=project["project_id"],
        text="What did the trainee do this week?",
        question_type="descriptive",
        status="active",
    )
    return project["project_id"], question["question_id"]


def _dataset(
    client: TestClient, headers: dict[str, str], project_id: str, question_id: str, label: str
) -> dict:
    return _create(
        client,
        headers,
        "/datasets",
        project_id=project_id,
        primary_question_id=question_id,
        status="committed",
        commit_manifest={"files": [{"path": f"{label}.csv", "checksum": f"sha256:{label}"}]},
    )


def _analysis_and_figure(
    client: TestClient, headers: dict[str, str], project_id: str, dataset_id: str, method: str
) -> tuple[str, str]:
    analysis = _create(
        client,
        headers,
        "/analyses",
        project_id=project_id,
        dataset_ids=[dataset_id],
        method_hash=method,
        code_version="v1",
        status="committed",
    )
    figure = _create(
        client,
        headers,
        "/visualizations",
        analysis_id=analysis["analysis_id"],
        viz_type="figure",
        file_path=f"figures/{method}.png",
        caption="A plot",
    )
    return analysis["analysis_id"], figure["viz_id"]


def test_recent_figures_put_the_newest_first_before_limiting_results(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, question_id = _briefing_project(client, admin_auth_headers)
    dataset = _dataset(client, admin_auth_headers, project_id, question_id, "input")
    _, older = _analysis_and_figure(
        client, admin_auth_headers, project_id, dataset["dataset_id"], "initial"
    )
    _, newer = _analysis_and_figure(
        client, admin_auth_headers, project_id, dataset["dataset_id"], "revised"
    )

    for recent_first, expected in ((False, older), (True, newer)):
        response = client.get(
            "/visualizations",
            params={"project_id": project_id, "recent_first": recent_first, "limit": 1},
            headers=admin_auth_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["meta"]["total"] == 2
        assert [row["viz_id"] for row in response.json()["data"]] == [expected]


def test_visualizations_filter_by_author(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, question_id = _briefing_project(client, admin_auth_headers)
    dataset = _dataset(client, admin_auth_headers, project_id, question_id, "input")
    _, viz_id = _analysis_and_figure(
        client, admin_auth_headers, project_id, dataset["dataset_id"], "fit"
    )
    author = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]

    mine = client.get(
        "/visualizations",
        params={"project_id": project_id, "created_by": author},
        headers=admin_auth_headers,
    )
    assert mine.status_code == 200
    assert [v["viz_id"] for v in mine.json()["data"]] == [viz_id]

    someone_else = client.get(
        "/visualizations",
        params={
            "project_id": project_id,
            "created_by": "00000000-0000-0000-0000-000000000000",
        },
        headers=admin_auth_headers,
    )
    assert someone_else.status_code == 200
    assert someone_else.json()["data"] == []


@pytest.mark.parametrize(
    ("path", "key"),
    [
        ("/notes", "note_id"),
        ("/datasets", "dataset_id"),
        ("/claims", "claim_id"),
        ("/visualizations", "viz_id"),
    ],
)
def test_activity_lists_include_since_and_exclude_until(
    client: TestClient, admin_auth_headers: dict[str, str], path: str, key: str
) -> None:
    project_id, question_id = _briefing_project(client, admin_auth_headers)
    if path == "/visualizations":
        dataset = _dataset(client, admin_auth_headers, project_id, question_id, "series")
        analysis = _create(
            client,
            admin_auth_headers,
            "/analyses",
            project_id=project_id,
            dataset_ids=[dataset["dataset_id"]],
            method_hash="method",
            code_version="v1",
            status="committed",
        )
    records = {}
    for label in ("before", "start", "inside", "end", "after"):
        if path == "/notes":
            records[label] = _create(
                client, admin_auth_headers, path, project_id=project_id, raw_content=label
            )
        elif path == "/claims":
            records[label] = _create(
                client,
                admin_auth_headers,
                path,
                project_id=project_id,
                statement=label,
                confidence=70,
            )
        elif path == "/visualizations":
            records[label] = _create(
                client,
                admin_auth_headers,
                path,
                analysis_id=analysis["analysis_id"],
                viz_type="line",
                file_path=f"{label}.png",
            )
        else:
            records[label] = _dataset(client, admin_auth_headers, project_id, question_id, label)

    response = client.get(
        path,
        params={
            "project_id": project_id,
            "since": records["start"]["created_at"],
            "until": records["end"]["created_at"],
        },
        headers=admin_auth_headers,
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["meta"]["total"] == 2
    expected = [records["start"][key], records["inside"][key]]
    assert sorted(item[key] for item in page["data"]) == sorted(expected)


def test_progress_review_briefing_is_person_and_window_scoped(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, question_id = _briefing_project(client, admin_auth_headers)
    trainee = register_test_user(client)
    _create(
        client,
        admin_auth_headers,
        f"/projects/{project_id}/members",
        user_id=trainee.user_id,
        role="contributor",
    )
    dataset_id = _dataset(client, admin_auth_headers, project_id, question_id, "input")[
        "dataset_id"
    ]
    owner = client.get("/auth/me", headers=admin_auth_headers).json()["data"]["user_id"]
    contributions = {
        owner: _analysis_and_figure(client, admin_auth_headers, project_id, dataset_id, "fit"),
        trainee.user_id: _analysis_and_figure(
            client, trainee.headers, project_id, dataset_id, "check"
        ),
    }

    def briefing(author: str, since: str) -> dict:
        response = client.post(
            "/assistant/decision-context",
            json={
                "task_kind": "progress_review",
                "query": "What did this person do since the last meeting?",
                "project_id": project_id,
                "created_by": author,
                "since": since,
            },
            headers=admin_auth_headers,
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    for author, (analysis_id, viz_id) in contributions.items():
        within_window = briefing(author, FAR_PAST)
        assert [item["analysis_id"] for item in within_window["analyses"]] == [analysis_id]
        assert [item["viz_id"] for item in within_window["visualizations"]] == [viz_id]

        after_window = briefing(author, FAR_FUTURE)
        assert after_window["analyses"] == []
        assert after_window["visualizations"] == []
