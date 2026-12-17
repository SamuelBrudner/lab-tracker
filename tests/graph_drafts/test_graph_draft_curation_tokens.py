"""What a graph_curate token can do under an owner’s grant."""

from __future__ import annotations

from fastapi.testclient import TestClient

from lab_tracker.auth import (
    PAT_SCOPE_ALL,
    PAT_SCOPE_GRAPH_CURATE,
    PAT_SCOPE_STAGE_EVIDENCE,
    Role,
)
from tests.support.accounts import register_test_user
from tests.support.drafts import (
    create_project,
    project_note_question,
)
from tests.support.drafts_delegation import (
    curation_patch,
    draft_for_note,
    grant_curation,
    operations_by_semantic,
    question_operation,
    read_draft,
    settings_path,
    token_headers,
)
from tests.support.drafts_patches import link_note_operation


def test_graph_curate_token_stages_notes_only_on_the_direct_write_routes(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id = create_project(client, admin_auth_headers)
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)
    staged = client.post(
        "/notes",
        json={"project_id": project_id, "raw_content": "bench note", "status": "staged"},
        headers=token,
    )
    assert staged.status_code == 201, staged.text
    committed = client.post(
        "/notes",
        json={"project_id": project_id, "raw_content": "bench note", "status": "committed"},
        headers=token,
    )
    assert committed.status_code == 403, committed.text
    assert committed.json()["error"]["code"] == "service_forbidden"


def test_graph_curate_token_is_refused_until_the_owner_delegates(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    _project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)

    assert client.get(f"/graph-drafts/{change_set_id}", headers=token).status_code == 200
    accept_all = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
    assert accept_all.status_code == 403, accept_all.text
    assert "Delegated curation is off" in accept_all.json()["error"]["message"]
    operation_id = draft["operations"][0]["operation_id"]
    single = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{operation_id}",
        json={"status": "accepted"},
        headers=token,
    )
    assert single.status_code == 403, single.text
    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit", json={"message": "agent"}, headers=token
    )
    assert commit.status_code == 403, commit.text
    assert read_draft(client, admin_auth_headers, change_set_id)["status"] == "ready"


def test_all_scope_token_stays_refused_even_with_delegation_on(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    # Draft first, then grant, so the drafting pass never touched this draft.
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    grant_curation(client, admin_auth_headers, project_id, "full")
    for scope in (PAT_SCOPE_ALL, PAT_SCOPE_STAGE_EVIDENCE):
        token = token_headers(client, admin_auth_headers, scope=scope, role="admin")
        accept_all = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
        assert accept_all.status_code == 403, (scope, accept_all.text)
        commit = client.post(
            f"/graph-drafts/{change_set_id}/commit", json={"message": "agent"}, headers=token
        )
        assert commit.status_code == 403, (scope, commit.text)
        if scope == PAT_SCOPE_ALL:
            # The all-scope token reaches the service gate, which names the
            # credential to mint; the stage token is stopped by the middleware.
            assert "Curate graph (delegated)" in accept_all.json()["error"]["message"]
        else:
            assert accept_all.json()["error"]["code"] == "service_forbidden"
    assert read_draft(client, admin_auth_headers, change_set_id)["status"] == "ready"


def test_organize_grant_pre_accepts_links_and_leaves_the_rest_for_a_person(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    grant_curation(client, admin_auth_headers, project_id, "organize")
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    # The drafting pass already pre-accepted the link under the grant; the
    # question stayed proposed. Reset the link so the token's own accept is observed.
    assert draft["status"] == "ready"
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)
    operations = operations_by_semantic(draft)
    reopened = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{operations['link_note_to_question']['operation_id']}",
        json={"status": "proposed"},
        headers=admin_auth_headers,
    )
    assert reopened.status_code == 200, reopened.text

    accepted = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
    assert accepted.status_code == 200, accepted.text
    operations = operations_by_semantic(accepted.json()["data"])
    link = operations["link_note_to_question"]
    assert link["status"] == "accepted"
    assert link["acceptance_mode"] == "auto_accepted"
    assert link["accepted_at"] is not None
    question = operations["suggest_new_question"]
    assert question["status"] == "proposed"
    assert question["acceptance_mode"] is None

    outside = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{question['operation_id']}",
        json={"status": "accepted"},
        headers=token,
    )
    assert outside.status_code == 403, outside.text
    assert "does not admit suggest_new_question" in outside.json()["error"]["message"]

    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit", json={"message": "agent"}, headers=token
    )
    assert commit.status_code == 403, commit.text
    assert "still need a person" in commit.json()["error"]["message"]

    # The person finishes the review: their own accept is human_selected, and the
    # delegated accept keeps its honest label through commit.
    human = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{question['operation_id']}",
        json={"status": "accepted"},
        headers=admin_auth_headers,
    )
    assert human.status_code == 200, human.text
    committed = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "person commit"},
        headers=admin_auth_headers,
    )
    assert committed.status_code == 200, committed.text
    operations = operations_by_semantic(committed.json()["data"])
    assert operations["link_note_to_question"]["acceptance_mode"] == "auto_accepted"
    assert operations["link_note_to_question"]["status"] == "applied"
    assert operations["suggest_new_question"]["acceptance_mode"] == "human_selected"


def test_full_grant_lets_a_curate_token_accept_and_commit(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    # Draft first, then grant: the pass never touched this draft.
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    assert all(op["acceptance_mode"] is None for op in draft["operations"])
    grant_curation(client, admin_auth_headers, project_id, "full")
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)

    accepted = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
    assert accepted.status_code == 200, accepted.text
    assert {op["acceptance_mode"] for op in accepted.json()["data"]["operations"]} == {
        "auto_accepted"
    }
    committed = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "agent commit"},
        headers=token,
    )
    assert committed.status_code == 200, committed.text
    data = committed.json()["data"]
    assert data["status"] == "committed"
    me = client.get("/auth/me", headers=admin_auth_headers).json()["data"]
    assert data["committed_by"] == me["user_id"]
    assert {op["status"] for op in data["operations"]} == {"applied"}
    note = client.get(f"/notes/{note_id}", headers=admin_auth_headers).json()["data"]
    assert question_id in {target["entity_id"] for target in note["targets"]}
    new_question_id = operations_by_semantic(data)["suggest_new_question"]["result_entity_id"]
    created = client.get(f"/questions/{new_question_id}", headers=admin_auth_headers)
    assert created.status_code == 200, created.text
    assert created.json()["data"]["origin"] == "ai_suggested"


def test_curate_token_commit_still_requires_project_owner(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    contributor = register_test_user(client, role=Role.EDITOR)
    membership = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": contributor.user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert membership.status_code in {200, 201}, membership.text
    draft = draft_for_note(
        client,
        contributor.headers,
        note_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    grant_curation(client, admin_auth_headers, project_id, "organize")
    token = token_headers(client, contributor.headers, scope=PAT_SCOPE_GRAPH_CURATE, role="editor")

    accepted = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["data"]["operations"][0]["acceptance_mode"] == "auto_accepted"
    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit", json={"message": "agent"}, headers=token
    )
    assert commit.status_code == 403, commit.text
    assert "owner" in commit.json()["error"]["message"].lower()


def test_delegated_commit_is_refused_when_an_accepted_proposal_left_the_grant(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(question_operation(project_id), link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    grant_curation(client, admin_auth_headers, project_id, "full")
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)
    accepted = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
    assert accepted.status_code == 200, accepted.text
    assert {op["status"] for op in accepted.json()["data"]["operations"]} == {"accepted"}

    # The owner narrows the grant before the commit: the question no longer fits.
    narrowed = client.patch(
        settings_path(project_id),
        json={"delegated_curation": "organize", "delegated_curation_acknowledged": True},
        headers=admin_auth_headers,
    )
    assert narrowed.status_code == 200, narrowed.text
    commit = client.post(
        f"/graph-drafts/{change_set_id}/commit", json={"message": "agent"}, headers=token
    )
    assert commit.status_code == 403, commit.text
    assert "does not admit suggest_new_question" in commit.json()["error"]["message"]
    assert read_draft(client, admin_auth_headers, change_set_id)["status"] == "ready"


def test_delegated_principals_may_only_accept(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(link_note_operation(note_id, question_id)),
    )
    change_set_id = draft["change_set_id"]
    operation = draft["operations"][0]
    grant_curation(client, admin_auth_headers, project_id, "full")
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)
    path = f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}"
    for body in (
        {"status": "rejected"},
        {"status": "proposed"},
        {"status": "accepted", "review_note": "looks right"},
        {"status": "accepted", "payload": operation["payload"]},
        {"deferred": True},
        {"review_note": "note only"},
    ):
        response = client.patch(path, json=body, headers=token)
        assert response.status_code == 403, (body, response.text)
        assert "may only accept" in response.json()["error"]["message"]
    accepted = client.patch(path, json={"status": "accepted"}, headers=token)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["data"]["operations"][0]["acceptance_mode"] == "auto_accepted"


def test_delegated_principals_never_override_a_persons_verdict(
    client: TestClient, admin_auth_headers: dict[str, str]
) -> None:
    project_id, note_id, question_id = project_note_question(client, admin_auth_headers)
    draft = draft_for_note(
        client,
        admin_auth_headers,
        note_id,
        curation_patch(link_note_operation(note_id, question_id), question_operation(project_id)),
    )
    change_set_id = draft["change_set_id"]
    operations = operations_by_semantic(draft)
    link_path = (
        f"/graph-drafts/{change_set_id}/operations/"
        f"{operations['link_note_to_question']['operation_id']}"
    )
    question_path = (
        f"/graph-drafts/{change_set_id}/operations/"
        f"{operations['suggest_new_question']['operation_id']}"
    )
    assert (
        client.patch(link_path, json={"status": "rejected"}, headers=admin_auth_headers).status_code
        == 200
    )
    assert (
        client.patch(question_path, json={"deferred": True}, headers=admin_auth_headers).status_code
        == 200
    )
    grant_curation(client, admin_auth_headers, project_id, "full")
    token = token_headers(client, admin_auth_headers, scope=PAT_SCOPE_GRAPH_CURATE)

    for path in (link_path, question_path):
        refused = client.patch(path, json={"status": "accepted"}, headers=token)
        assert refused.status_code == 403, refused.text
        assert "verdict stands" in refused.json()["error"]["message"]
    # Accept-all skips both as well: one is decided, the other set aside.
    accepted = client.post(f"/graph-drafts/{change_set_id}/accept-all", headers=token)
    assert accepted.status_code == 200, accepted.text
    operations = operations_by_semantic(accepted.json()["data"])
    assert operations["link_note_to_question"]["status"] == "rejected"
    assert operations["suggest_new_question"]["status"] == "proposed"
    assert operations["suggest_new_question"]["acceptance_mode"] is None
