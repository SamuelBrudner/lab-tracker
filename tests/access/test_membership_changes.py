"""Only current owners and contributors may finish a pending change."""

from uuid import UUID

import pytest

from lab_tracker.api import LabTrackerAPI
from lab_tracker.auth import AuthContext, Role
from lab_tracker.errors import PermissionDeniedError
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository
from tests.support.accounts import register_test_user
from tests.support.concurrent_edits import pending_update
from tests.support.project_graph import create_record


def _scope(client, kind, *, member_role=Role.VIEWER):
    creator = register_test_user(client, role=Role.EDITOR)
    member = register_test_user(client, role=member_role)
    record = create_record(client, creator.headers, f"/{kind}s", name="Study")
    path = f"/{kind}s/{record[kind + '_id']}"
    _add(client, creator, path, member, "owner")
    return path, creator, member


def _add(client, creator, path, member, role):
    create_record(client, creator.headers, path + "/members", username=member.username, role=role)


def _roles(client, headers, path):
    response = client.get(path + "/members", headers=headers)
    assert response.status_code == 200, response.text
    return {m["user_id"]: m["role"] for m in response.json()["data"]}


def _demote_during(client, path, creator, owner, action, *, to="viewer", table=None):
    with pending_update(client.app.state.db_engine, table, action) as pending:
        result = client.patch(
            f"{path}/members/{owner.user_id}", headers=creator.headers, json={"role": to}
        )
        assert result.status_code == 200, result.text
    assert pending.result().status_code == 403
    assert action().status_code == 403


@pytest.mark.parametrize(
    "record", ["project", "session", "personal review", "project default", "delegation"]
)
def test_delayed_edits_require_the_current_role(client, record):
    root, creator, owner = _scope(client, "project")
    project = root.split("/")[-1]
    to = "viewer"
    if record == "project":
        path, table, fields = root, "projects", {"name": "Revised"}
    elif record == "session":
        session = create_record(
            client, creator.headers, "/sessions", project_id=project, session_type="operational"
        )
        path, table, fields = f"/sessions/{session['session_id']}", "sessions", {"status": "closed"}
    else:
        path = root + "/graph-draft-batch-settings"
        table = "graph_draft_batch_settings"
        if record != "personal review":
            path += "/project-default"
            to = "contributor"
        initial = client.patch(path, json={"run_at_local_time": "10:35"}, headers=owner.headers)
        assert initial.status_code == 200, initial.text
        fields = {"run_at_local_time": "09:30"}
        if record == "delegation":
            fields = {"delegated_curation": "organize", "delegated_curation_acknowledged": True}

    def edit():
        return client.patch(path, json=fields, headers=owner.headers)

    def reload_record():
        params = {"user_id": owner.user_id} if record == "personal review" else {}
        response = client.get(path, params=params, headers=creator.headers)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    before = reload_record()
    _demote_during(client, root, creator, owner, edit, to=to, table=table)
    assert reload_record() == before


@pytest.mark.parametrize("kind", ["project", "group"])
@pytest.mark.parametrize("action", ["invite", "promote", "remove"])
def test_former_owner_cannot_change_another_members_access(client, kind, action):
    path, creator, owner = _scope(client, kind)
    target = register_test_user(client)
    if action != "invite":
        _add(client, creator, path, target, "viewer")

    def change():
        members = f"{path}/members"
        if action == "invite":
            return client.post(
                members, headers=owner.headers, json={"username": target.username, "role": "owner"}
            )
        if action == "remove":
            return client.delete(f"{members}/{target.user_id}", headers=owner.headers)
        return client.patch(
            f"{members}/{target.user_id}", headers=owner.headers, json={"role": "owner"}
        )

    _demote_during(client, path, creator, owner, change)
    assert _roles(client, creator.headers, path).get(target.user_id) == (
        None if action == "invite" else "viewer"
    )


@pytest.mark.parametrize("scope", ["group", "project", "group projects"])
@pytest.mark.parametrize("operation", ["change", "remove"])
def test_delayed_membership_edit_preserves_the_new_sole_owner(
    client, admin_auth_headers, scope, operation
):
    if scope == "group projects":
        group, creator, _ = _scope(client, "group")
        project = create_record(
            client, creator.headers, "/projects", name="Field", group_id=group.split("/")[-1]
        )
        path = "/projects/" + project["project_id"]
        target = register_test_user(client)
        _add(client, creator, path, target, "viewer")
    else:
        path, creator, target = _scope(client, scope)
        response = client.patch(
            f"{path}/members/{target.user_id}", headers=creator.headers, json={"role": "viewer"}
        )
        assert response.status_code == 200
    member = f"{path}/members/{target.user_id}"

    def edit():
        if scope == "group projects":
            bulk = f"{group}/project-memberships"
            if operation == "remove":
                return client.delete(f"{bulk}/{target.user_id}", headers=admin_auth_headers)
            return client.post(
                bulk,
                headers=admin_auth_headers,
                json={"username": target.username, "role": "contributor"},
            )
        if operation == "remove":
            return client.delete(member, headers=admin_auth_headers)
        return client.patch(member, headers=admin_auth_headers, json={"role": "contributor"})

    with pending_update(client.app.state.db_engine, None, edit) as pending:
        promoted = client.patch(member, headers=admin_auth_headers, json={"role": "owner"})
        assert promoted.status_code == 200, promoted.text
        removed = client.delete(f"{path}/members/{creator.user_id}", headers=admin_auth_headers)
        assert removed.status_code == 200, removed.text

    assert _roles(client, admin_auth_headers, path) == {target.user_id: "owner"}
    response = pending.result()
    assert response.status_code == 422, response.text
    message = response.json()["error"]["message"]
    if scope == "group projects":
        verb = "remove" if operation == "remove" else "demote"
        assert message.startswith(f"Cannot {verb} the last owner from projects:")
        assert project["project_id"] in message
    else:
        assert message == f"{scope.title()}s must keep at least one owner."


def test_inherited_owner_must_still_manage_the_source_group_when_detaching(client):
    group, creator, owner = _scope(client, "group")
    project = create_record(
        client, creator.headers, "/projects", name="Study", group_id=group.split("/")[-1]
    )
    path = "/projects/" + project["project_id"]

    def detach():
        return client.patch(path, headers=owner.headers, json={"group_id": None})

    _demote_during(client, group, creator, owner, detach, table="projects")
    assert (
        client.get(path, headers=creator.headers).json()["data"]["group_id"] == project["group_id"]
    )


@pytest.mark.parametrize("action", ["delete group", "add project"])
def test_losing_group_ownership_blocks_delayed_changes(client, action):
    path, creator, editor = _scope(client, "group", member_role=Role.EDITOR)
    group_id = path.split("/")[-1]

    def change():
        if action == "delete group":
            return client.delete(path, headers=editor.headers)
        return client.post(
            "/projects",
            headers=editor.headers,
            json={"name": "Field", "group_id": group_id},
        )

    _demote_during(client, path, creator, editor, change)
    assert client.get(path, headers=creator.headers).status_code == 200
    assert client.get("/projects", headers=creator.headers).json()["data"] == []


def test_a_new_project_stops_a_pending_group_deletion(client):
    path, creator, owner = _scope(client, "group")
    group_id = path.split("/")[-1]

    def remove():
        return client.delete(path, headers=owner.headers)

    with pending_update(client.app.state.db_engine, None, remove) as pending:
        project = create_record(
            client, creator.headers, "/projects", name="Field", group_id=group_id
        )
    result = pending.result()
    assert result.status_code == 422, result.text
    assert client.get(path, headers=creator.headers).status_code == 200
    reloaded = client.get("/projects/" + project["project_id"], headers=owner.headers)
    assert reloaded.status_code == 200, reloaded.text
    assert reloaded.json()["data"]["group_id"] == group_id


@pytest.mark.parametrize("change", ["demotion", "group move"])
def test_direct_project_deletion_respects_current_ownership(client, change):
    path, creator, owner = _scope(client, "project")
    project_id = UUID(path.split("/")[-1])
    actor = AuthContext(user_id=UUID(owner.user_id), role=Role.VIEWER)
    group_id = None
    if change == "group move":
        group_id = create_record(client, creator.headers, "/groups", name="Field")["group_id"]

    def remove():
        with client.app.state.db_session_factory() as session:
            api = LabTrackerAPI(repository=SQLAlchemyLabTrackerRepository(session))
            return api.delete_project(project_id, actor=actor)

    with pending_update(client.app.state.db_engine, None, remove) as pending:
        if change == "demotion":
            changed = client.patch(
                f"{path}/members/{owner.user_id}", json={"role": "viewer"}, headers=creator.headers
            )
        else:
            changed = client.patch(path, json={"group_id": group_id}, headers=creator.headers)
        assert changed.status_code == 200, changed.text

    with pytest.raises(PermissionDeniedError):
        pending.result()
    assert client.delete(path, headers=owner.headers).status_code == 403
    reloaded = client.get(path, headers=creator.headers)
    assert reloaded.status_code == 200, reloaded.text
    assert reloaded.json()["data"]["group_id"] == group_id
