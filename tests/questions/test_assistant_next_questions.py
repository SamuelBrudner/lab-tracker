"""Pure-function tests for the next-questions ranking payload."""

from __future__ import annotations

import pytest

from lab_tracker.assistant_next_questions import build_next_questions_payload


def _goal() -> dict[str, object]:
    return {
        "goal_id": "goal-1",
        "project_id": "project-1",
        "title": "Submit odor paper",
        "status": "planned",
        "links": [
            {"entity_type": "question", "entity_id": "question-1", "link_status": "committed"}
        ],
    }


def _question() -> dict[str, object]:
    return {
        "question_id": "question-1",
        "project_id": "project-1",
        "text": "Which control supports the odor claim?",
        "status": "active",
    }


@pytest.mark.parametrize("claim_status", ["proposed", "testing", "rejected"])
def test_unsupported_claims_do_not_answer_a_question(claim_status: str) -> None:
    claims = [
        {
            "claim_id": "claim-1",
            "status": claim_status,
            "answers_question_ids": ["question-1"],
        }
    ]

    payload = build_next_questions_payload([_goal()], [_question()], claims)

    assert [item["question"]["question_id"] for item in payload["data"]] == ["question-1"]


def test_supported_claim_answers_a_question() -> None:
    claims = [
        {
            "claim_id": "claim-1",
            "status": "supported",
            "answers_question_ids": ["question-1"],
        }
    ]

    payload = build_next_questions_payload([_goal()], [_question()], claims)

    assert payload["data"] == []
    assert "unanswered" in payload["meta"]["empty_reason"]


def test_truncation_is_reported_only_when_the_caller_tracks_it() -> None:
    untracked = build_next_questions_payload([_goal()], [_question()], [])
    assert "inputs_truncated" not in untracked["meta"]

    entry = {"list": "claims", "project_id": "p", "status": "supported", "fetched": 1, "total": 2}
    tracked = build_next_questions_payload([_goal()], [_question()], [], truncated_inputs=[entry])
    assert tracked["meta"]["inputs_truncated"] is True
    assert tracked["meta"]["truncated_inputs"] == [entry]

    empty = build_next_questions_payload([], [], [], truncated_inputs=[entry])
    assert empty["meta"]["inputs_truncated"] is True


def test_goal_link_changes_the_top_choice_in_both_clients(client, admin_auth_headers):
    from contextlib import closing

    from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings
    from lab_tracker_client import LabTracker

    def create(path, **fields):
        result = client.post(path, headers=admin_auth_headers, json=fields)
        assert result.status_code == 201, result.text
        return result.json()["data"]

    project = create("/projects", name="Ranking")["project_id"]
    goal = create(f"/projects/{project}/goals", title="Goal", goal_type="paper")["goal_id"]
    alpha, zulu = [
        create(
            "/questions",
            project_id=project,
            status="active",
            text=text,
            question_type="descriptive",
        )["question_id"]
        for text in ("Alpha?", "Zulu?")
    ]
    token = admin_auth_headers["Authorization"].split()[1]
    settings = MCPSettings(base_url="http://testserver", api_key=token)
    with (
        LabTracker(
            base_url=settings.base_url, access_token=token, transport=client._transport
        ) as sdk,
        closing(LabTrackerAPIClient(settings, transport=client._transport)) as mcp,
    ):

        def choices():
            return [
                api.next_questions(project_id=project, limit=1)["data"][0]["question"][
                    "question_id"
                ]
                for api in (sdk, mcp)
            ]

        assert choices() == [alpha, alpha]
        link = create(
            f"/goals/{goal}/links", entity_type="question", entity_id=zulu, relation="addresses"
        )
        assert choices() == [zulu, zulu]
        dropped = client.delete(
            f"/goals/{goal}/links/{link['link_id']}", headers=admin_auth_headers
        )
        assert dropped.is_success
        assert choices() == [alpha, alpha]
