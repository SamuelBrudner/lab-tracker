from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient

from lab_tracker.auth import Role
from lab_tracker.db_models import QuestionModel
from tests.support.database import alembic_config


def _login_headers(client: TestClient, username: str, password: str = "secret") -> dict[str, str]:
    response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['data']['access_token']}"}


def _register_user(
    client: TestClient,
    *,
    role: Role = Role.EDITOR,
) -> tuple[dict[str, str], str]:
    username = f"offboarding-{role.value}-{uuid4().hex[:8]}"
    user = client.app.state.auth_service.register_user(
        username=username,
        password="secret",
        role=role,
    )
    return _login_headers(client, username), str(user.user_id)


def _create_attributed_question(
    client: TestClient,
    headers: dict[str, str],
    *,
    project_id: str,
    label: str,
) -> str:
    response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": f"{label} question",
            "question_type": "descriptive",
        },
        headers=headers,
    )
    assert response.status_code == 201
    return response.json()["data"]["question_id"]


def _clear_question_attribution_fk(client: TestClient, question_id: str) -> None:
    with client.app.state.db_session_factory() as session:
        row = session.get(QuestionModel, question_id)
        assert row is not None
        row.created_by_user_id = None
        session.commit()


def _create_visualization_for_user(
    client: TestClient,
    *,
    admin_headers: dict[str, str],
    source_headers: dict[str, str],
    project_id: str,
) -> str:
    question_id = _create_attributed_question(
        client, admin_headers, project_id=project_id, label="Admin scaffold"
    )
    dataset_response = client.post(
        "/datasets",
        json={"project_id": project_id, "primary_question_id": question_id},
        headers=admin_headers,
    )
    assert dataset_response.status_code == 201, dataset_response.text
    dataset_id = dataset_response.json()["data"]["dataset_id"]
    analysis_response = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "admin-method",
            "code_version": "admin-code",
        },
        headers=admin_headers,
    )
    assert analysis_response.status_code == 201, analysis_response.text
    analysis_id = analysis_response.json()["data"]["analysis_id"]
    visualization_response = client.post(
        "/visualizations",
        json={
            "analysis_id": analysis_id,
            "viz_type": "line",
            "file_path": "figures/source-only.png",
        },
        headers=source_headers,
    )
    assert visualization_response.status_code == 201, visualization_response.text
    return visualization_response.json()["data"]["viz_id"]


@pytest.mark.parametrize("role", [Role.EDITOR, Role.ADMIN])
def test_project_membership_revoke_requires_export_when_access_ends(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    role: Role,
):
    source_headers, source_user_id = _register_user(client, role=role)
    project_id = client.post(
        "/projects",
        json={"name": "Direct offboarding"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    member = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": source_user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert member.status_code == 201
    question_id = _create_attributed_question(
        client, source_headers, project_id=project_id, label="handoff"
    )
    question_path = f"/questions/{question_id}"
    member_path = f"/projects/{project_id}/members/{source_user_id}"
    if role != Role.ADMIN:
        blocked = client.delete(member_path, headers=admin_auth_headers)
        assert blocked.status_code == 422
        assert "Export or reassign" in blocked.json()["error"]["message"]
        assert client.get(question_path, headers=source_headers).status_code == 200

        export = client.post(f"/record-exports/users/{source_user_id}", headers=admin_auth_headers)
        assert export.status_code == 200
        assert export.json()["data"]["export_event_id"]

    removed = client.delete(member_path, headers=admin_auth_headers)
    assert removed.status_code == 200
    expected = 200 if role == Role.ADMIN else 404
    assert client.get(question_path, headers=source_headers).status_code == expected


@pytest.mark.parametrize("only_record", ["session", "visualization"])
def test_contributor_with_one_record_keeps_access_until_export(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    only_record: str,
):
    source_headers, source_user_id = _register_user(client, role=Role.VIEWER)
    project_id = client.post(
        "/projects",
        json={"name": "Session visualization offboarding"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    member = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": source_user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert member.status_code == 201
    sessions, visualizations = [], []
    if only_record == "session":
        session = client.post(
            "/sessions",
            json={"project_id": project_id, "session_type": "operational"},
            headers=source_headers,
        )
        assert session.status_code == 201, session.text
        sessions.append(session.json()["data"]["session_id"])
    else:
        viz_id = _create_visualization_for_user(
            client,
            admin_headers=admin_auth_headers,
            source_headers=source_headers,
            project_id=project_id,
        )
        visualizations.append(viz_id)

    blocked = client.delete(
        f"/projects/{project_id}/members/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert blocked.status_code == 422
    assert "Export or reassign" in blocked.json()["error"]["message"]
    assert client.get(f"/projects/{project_id}", headers=source_headers).status_code == 200

    export = client.post(
        f"/record-exports/users/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert export.status_code == 200, export.text
    exported_records = export.json()["data"]["records"]
    assert [item["session_id"] for item in exported_records["sessions"]] == sessions
    assert [item["viz_id"] for item in exported_records["visualizations"]] == visualizations

    removed = client.delete(
        f"/projects/{project_id}/members/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert removed.status_code == 200
    assert client.get(f"/projects/{project_id}", headers=source_headers).status_code == 404


@pytest.mark.parametrize(
    ("collection", "key"),
    [
        ("experiments", "experiment_id"),
        ("exploration_nodes", "node_id"),
        ("claim_edges", "edge_id"),
    ],
)
@pytest.mark.parametrize("earlier_export", [False, True], ids=["sole-record", "after-export"])
def test_new_work_must_be_in_the_handoff(
    client, admin_auth_headers, collection, key, earlier_export
):
    author, user_id = _register_user(client, role=Role.VIEWER)

    def create(path, payload, headers=admin_auth_headers):
        response = client.post(path, json=payload, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()["data"]

    def export():
        result = client.post(f"/record-exports/users/{user_id}", headers=admin_auth_headers)
        assert result.status_code == 200, result.text
        return result.json()["data"]

    project_id = create("/projects", {"name": "Project handoff"})["project_id"]
    members = f"/projects/{project_id}/members"
    create(members, {"user_id": user_id, "role": "contributor"})
    parent_author = author if earlier_export else admin_auth_headers
    if collection == "experiments":
        parent = create(
            "/questions",
            {
                "project_id": project_id,
                "text": "Which sample?",
                "status": "active",
                "question_type": "descriptive",
            },
            parent_author,
        )
        path = "/experiments"
        payload = {
            "project_id": project_id,
            "name": "Follow-up",
            "primary_question_id": parent["question_id"],
        }
    else:
        claim = create(
            "/claims",
            {"project_id": project_id, "statement": "Initial result", "confidence": 80},
            parent_author,
        )
        if collection == "claim_edges":
            target = create(
                "/claims",
                {"project_id": project_id, "statement": "Related result", "confidence": 75},
            )
            path = f"/claims/{claim['claim_id']}/edges"
            payload = {"target_claim_id": target["claim_id"], "relation": "extends"}
        else:
            path = "/exploration-nodes"
            payload = {
                "project_id": project_id,
                "node_type": "decision",
                "title": "Next sample",
                "choice": "Replicate",
                "alternatives_considered": ["Stop"],
                "target": {"entity_type": "claim", "entity_id": claim["claim_id"]},
                "rationale": "Confirm the result.",
            }
    if earlier_export:
        initial = export()
        assert initial["project_ids"] == [project_id]
        assert initial["records"][collection] == []

    record = create(path, payload, author)
    assert record["created_by"] == user_id
    read_path = path if collection == "claim_edges" else f"{path}/{record[key]}"
    assert client.get(read_path, headers=author).status_code == 200
    blocked = client.delete(f"{members}/{user_id}", headers=admin_auth_headers)
    assert blocked.status_code == 422
    assert "Export or reassign" in blocked.json()["error"]["message"]
    assert client.get(read_path, headers=author).status_code == 200

    fresh = export()
    assert fresh["project_ids"] == [project_id]
    assert [row[key] for row in fresh["records"][collection]] == [record[key]]
    if collection == "claim_edges":
        links = [
            node
            for node in fresh["provenance"]["@graph"]
            if node.get("@type") == "lab:ClaimRelation"
        ]
        assert [node["@id"] for node in links] == [
            f"http://testserver/claim-relations/{record[key]}"
        ]
        if not earlier_export:
            assert fresh["records"]["claims"] == []
    assert client.delete(f"{members}/{user_id}", headers=admin_auth_headers).status_code == 200
    assert client.get(read_path, headers=author).status_code == 404


@pytest.mark.parametrize("upgrade_existing_transfer", [False, True])
def test_receiving_an_existing_claim_link_requires_a_new_handoff(
    client, admin_auth_headers, upgrade_existing_transfer
):
    headers = admin_auth_headers
    donor, donor_id = _register_user(client)
    recipient, recipient_id = _register_user(client)

    def create(path, actor=headers, **data):
        result = client.post(path, json=data, headers=actor)
        assert result.status_code == 201, result.text
        return result.json()["data"]

    project = create("/projects", name="Claim link handoff")["project_id"]
    members = f"/projects/{project}/members"
    for user_id in (donor_id, recipient_id):
        create(members, user_id=user_id, role="contributor")
    source, target = [
        create("/claims", project_id=project, statement=text, confidence=75)["claim_id"]
        for text in ("Revised result", "Original result")
    ]
    path = f"/claims/{source}/edges"
    edge = create(path, donor, target_claim_id=target, relation="extends")
    _create_attributed_question(client, recipient, project_id=project, label="Prior work")
    export = f"/record-exports/users/{recipient_id}"
    previous = client.post(export, headers=headers).json()["data"]
    assert previous["project_ids"] == [project]
    assert previous["records"]["claim_edges"] == []

    create("/ownership-reassignments", from_user_id=donor_id, to_user_id=recipient_id)
    if upgrade_existing_transfer:
        # The previous schema kept only the counts in the transfer audit.
        command.downgrade(alembic_config(), "0069_create_receipts")
        command.upgrade(alembic_config(), "head")

    member = f"{members}/{recipient_id}"
    assert client.delete(member, headers=headers).status_code == 422
    [received] = client.get(path, headers=recipient).json()["data"]
    assert received["edge_id"] == edge["edge_id"]
    assert received["created_at"] == edge["created_at"]
    assert received["created_by_user_id"] == recipient_id
    fresh = client.post(export, headers=headers).json()["data"]
    assert fresh["records"]["claim_edges"] == [received]
    assert client.delete(member, headers=headers).status_code == 200
    assert client.get(path, headers=recipient).status_code == 404


def test_handoff_keeps_staged_attachments_and_expires_on_upload_or_deletion(
    client, admin_auth_headers
):
    headers = admin_auth_headers
    author, user_id = _register_user(client)
    project = client.post("/projects", headers=headers, json={"name": "Live uploads"}).json()[
        "data"
    ]["project_id"]
    members = f"/projects/{project}/members"
    assert (
        client.post(
            members, json={"user_id": user_id, "role": "contributor"}, headers=headers
        ).status_code
        == 201
    )
    question = _create_attributed_question(client, headers, project_id=project, label="Inputs")
    created = client.post(
        "/datasets",
        json={
            "project_id": project,
            "primary_question_id": question,
            "commit_manifest": {"files": [{"path": "old.csv", "checksum": "old"}]},
        },
        headers=author,
    )
    assert created.status_code == 201, created.text
    dataset = created.json()["data"]["dataset_id"]

    def exported_files():
        result = client.post(f"/record-exports/users/{user_id}", headers=headers)
        assert result.status_code == 200, result.text
        [record] = result.json()["data"]["records"]["datasets"]
        assert record["status"] == "staged"
        assert record["dataset_id"] == dataset
        return [(f["path"], f["checksum"]) for f in record["commit_manifest"]["files"]]

    before = [("old.csv", "old")]
    assert exported_files() == before
    body = b"reading,4"
    files = f"/datasets/{dataset}/files"
    upload = client.post(files, files={"file": ("new.csv", body, "text/csv")}, headers=author)
    assert upload.status_code == 201, upload.text
    file_id = upload.json()["data"]["file_id"]
    member = f"{members}/{user_id}"
    assert client.delete(member, headers=headers).status_code == 422
    assert client.get(f"{files}/{file_id}/download", headers=author).content == body
    assert exported_files() == [*before, ("new.csv", hashlib.sha256(body).hexdigest())]

    assert client.delete(f"{files}/{file_id}", headers=author).is_success
    assert client.delete(member, headers=headers).status_code == 422
    assert exported_files() == before
    assert client.delete(member, headers=headers).status_code == 200
    assert client.get(files, headers=author).status_code == 404


@pytest.mark.parametrize("handoff", ["export", "reassign"])
def test_project_membership_revoke_blocks_legacy_null_fk_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    handoff: str,
):
    source_headers, source_user_id = _register_user(client, role=Role.EDITOR)
    project_id = client.post(
        "/projects",
        json={"name": "Legacy offboarding"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    member = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": source_user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert member.status_code == 201
    question_id = _create_attributed_question(
        client,
        source_headers,
        project_id=project_id,
        label="legacy handoff",
    )
    _clear_question_attribution_fk(client, question_id)

    blocked = client.delete(
        f"/projects/{project_id}/members/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert blocked.status_code == 422
    assert "Export or reassign" in blocked.json()["error"]["message"]

    if handoff == "export":
        export = client.post(
            f"/record-exports/users/{source_user_id}",
            headers=admin_auth_headers,
        )
        assert export.status_code == 200
        exported_questions = export.json()["data"]["records"]["questions"]
        assert [item["question_id"] for item in exported_questions] == [question_id]
    else:
        _, successor = _register_user(client, role=Role.EDITOR)
        transfer = client.post(
            "/ownership-reassignments",
            json={"from_user_id": source_user_id, "to_user_id": successor},
            headers=admin_auth_headers,
        )
        assert transfer.status_code == 201, transfer.text
        assert transfer.json()["data"]["record_counts"]["questions"] == 1
        saved = client.get(f"/questions/{question_id}", headers=admin_auth_headers).json()["data"]
        assert saved["created_by_user_id"] == successor
        assert saved["created_by"] == successor

    removed = client.delete(
        f"/projects/{project_id}/members/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert removed.status_code == 200
    assert client.get(f"/questions/{question_id}", headers=source_headers).status_code == 404


@pytest.mark.parametrize("operation", ["remove", "patch", "upsert", "detach", "move"])
@pytest.mark.parametrize("direct_grant", [False, True], ids=["inherited-only", "direct-access"])
def test_group_changes_require_handoff_only_when_the_author_loses_access(
    client, admin_auth_headers, operation, direct_grant
):
    owner, _ = _register_user(client, role=Role.EDITOR)
    departing, user_id = _register_user(client, role=Role.EDITOR)
    group = client.post("/groups", headers=owner, json={"name": "Group handoff"}).json()["data"]
    group_id = group["group_id"]
    added = client.post(
        f"/groups/{group_id}/members",
        headers=owner,
        json={"user_id": user_id, "role": "owner"},
    )
    assert added.status_code == 201, added.text
    project = client.post(
        "/projects",
        json={"name": "Child project", "group_id": group_id},
        headers=admin_auth_headers,
    ).json()["data"]
    question_id = _create_attributed_question(
        client, departing, project_id=project["project_id"], label="child project"
    )
    member = f"/groups/{group_id}/members/{user_id}"
    project_path = f"/projects/{project['project_id']}"
    if direct_grant:
        direct = client.post(
            f"{project_path}/members",
            headers=admin_auth_headers,
            json={"user_id": user_id, "role": "viewer"},
        )
        assert direct.status_code == 201
    new_group_id = None
    if operation == "move":
        destination = client.post("/groups", headers=owner, json={"name": "New group"})
        assert destination.status_code == 201
        new_group_id = destination.json()["data"]["group_id"]

    def change():
        if operation == "remove":
            return client.delete(member, headers=owner)
        if operation == "patch":
            return client.patch(member, headers=owner, json={"role": "viewer"})
        if operation == "upsert":
            return client.post(
                f"/groups/{group_id}/members",
                headers=owner,
                json={"user_id": user_id, "role": "viewer"},
            )
        return client.patch(
            project_path, headers=admin_auth_headers, json={"group_id": new_group_id}
        )

    question_path = f"/questions/{question_id}"
    assert client.get(question_path, headers=departing).status_code == 200
    if not direct_grant:
        blocked = change()
        assert blocked.status_code == 422, blocked.text
        assert "Export or reassign" in blocked.json()["error"]["message"]
        assert client.get(question_path, headers=departing).status_code == 200
        export = client.post(f"/record-exports/users/{user_id}", headers=admin_auth_headers)
        assert export.status_code == 200, export.text
        questions = export.json()["data"]["records"]["questions"]
        assert [item["question_id"] for item in questions] == [question_id]

    changed = change()
    assert changed.status_code == (201 if operation == "upsert" else 200), changed.text
    assert client.get(question_path, headers=departing).status_code == (
        200 if direct_grant else 404
    )
    assert client.get(question_path, headers=admin_auth_headers).status_code == 200
    if operation != "detach":
        assert client.get(question_path, headers=owner).status_code == 200


def test_group_read_access_preserves_work_after_direct_membership_ends(client, admin_auth_headers):
    author, user_id = _register_user(client)
    group = client.post(
        "/groups", headers=admin_auth_headers, json={"name": "Shared", "group_read_all": True}
    ).json()["data"]
    group_path = f"/groups/{group['group_id']}"
    project_id = client.post(
        "/projects",
        headers=admin_auth_headers,
        json={"name": "Child", "group_id": group["group_id"]},
    ).json()["data"]["project_id"]
    project_members = f"/projects/{project_id}/members"
    for path, role in [(f"{group_path}/members", "viewer"), (project_members, "contributor")]:
        added = client.post(
            path, headers=admin_auth_headers, json={"user_id": user_id, "role": role}
        )
        assert added.status_code == 201
    question = _create_attributed_question(client, author, project_id=project_id, label="Shared")
    removed = client.delete(f"{project_members}/{user_id}", headers=admin_auth_headers)
    assert removed.status_code == 200
    assert client.get(f"/questions/{question}", headers=author).status_code == 200

    disable = {"group_read_all": False}
    blocked = client.patch(group_path, headers=admin_auth_headers, json=disable)
    assert blocked.status_code == 422
    assert client.get(f"/questions/{question}", headers=author).status_code == 200
    exported = client.post(f"/record-exports/users/{user_id}", headers=admin_auth_headers)
    assert exported.status_code == 200
    assert client.patch(group_path, headers=admin_auth_headers, json=disable).status_code == 200
    assert client.get(f"/questions/{question}", headers=author).status_code == 404


def test_bulk_removal_keeps_access_to_independently_granted_projects(client, admin_auth_headers):
    owner, _ = _register_user(client)
    author, user_id = _register_user(client)
    group = client.post("/groups", headers=owner, json={"name": "Two projects"}).json()["data"]
    members = f"/groups/{group['group_id']}/members"
    added = client.post(members, headers=owner, json={"user_id": user_id, "role": "owner"})
    assert added.status_code == 201
    questions = {}
    for name in ("Retained", "Departing"):
        project = client.post(
            "/projects",
            headers=admin_auth_headers,
            json={"group_id": group["group_id"], "name": name},
        ).json()["data"]
        project_id = project["project_id"]
        question_id = _create_attributed_question(client, author, project_id=project_id, label=name)
        questions[name] = f"/questions/{question_id}"
        if name == "Retained":
            direct = client.post(
                f"/projects/{project_id}/members",
                headers=admin_auth_headers,
                json={"user_id": user_id, "role": "contributor"},
            )
            assert direct.status_code == 201

    blocked = client.delete(f"{members}/{user_id}", headers=owner)
    assert blocked.status_code == 422
    exported = client.post(f"/record-exports/users/{user_id}", headers=admin_auth_headers)
    assert exported.status_code == 200
    # A later edit in the project they keep must not block the other project's handoff.
    edit = client.patch(questions["Retained"], headers=author, json={"text": "Still working?"})
    assert edit.status_code == 200
    removed = client.delete(f"{members}/{user_id}", headers=owner)
    assert removed.status_code == 200, removed.text
    assert client.get(questions["Retained"], headers=author).status_code == 200
    assert client.get(questions["Departing"], headers=author).status_code == 404


def test_group_bulk_offboard_allows_reassignment_before_revoke(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    source_headers, source_user_id = _register_user(client)
    _, successor_user_id = _register_user(client, role=Role.VIEWER)
    group_id = client.post(
        "/groups",
        json={"name": "Bulk offboarding"},
        headers=admin_auth_headers,
    ).json()["data"]["group_id"]
    project_id = client.post(
        "/projects",
        json={"name": "Bulk project", "group_id": group_id},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    onboard = client.post(
        f"/groups/{group_id}/project-memberships",
        json={"user_id": source_user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert onboard.status_code == 200
    _create_attributed_question(
        client,
        source_headers,
        project_id=project_id,
        label="bulk",
    )

    blocked = client.delete(
        f"/groups/{group_id}/project-memberships/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert blocked.status_code == 422

    reassignment = client.post(
        "/ownership-reassignments",
        json={
            "from_user_id": source_user_id,
            "to_user_id": successor_user_id,
            "reason": "Offboarding",
        },
        headers=admin_auth_headers,
    )
    assert reassignment.status_code == 201

    removed = client.delete(
        f"/groups/{group_id}/project-memberships/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert removed.status_code == 200
    assert [item["user_id"] for item in removed.json()["data"]] == [source_user_id]


@pytest.mark.parametrize("change_after_export", ["create", "update"])
def test_project_membership_revoke_requires_export_fresher_than_attributed_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
    change_after_export: str,
):
    source_headers, source_user_id = _register_user(client)
    project_id = client.post(
        "/projects",
        json={"name": "Stale export offboarding"},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    member = client.post(
        f"/projects/{project_id}/members",
        json={"user_id": source_user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert member.status_code == 201
    early_question_id = _create_attributed_question(
        client,
        source_headers,
        project_id=project_id,
        label="early",
    )
    early_export = client.post(
        f"/record-exports/users/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert early_export.status_code == 200, early_export.text
    assert [
        item["question_id"] for item in early_export.json()["data"]["records"]["questions"]
    ] == [early_question_id]

    if change_after_export == "create":
        _create_attributed_question(
            client,
            source_headers,
            project_id=project_id,
            label="late",
        )
    else:
        edited = client.patch(
            f"/questions/{early_question_id}",
            json={"text": "early question, revised after the export"},
            headers=source_headers,
        )
        assert edited.status_code == 200, edited.text

    blocked = client.delete(
        f"/projects/{project_id}/members/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert blocked.status_code == 422, blocked.text
    assert "Export or reassign" in blocked.json()["error"]["message"]
    assert project_id in blocked.json()["error"]["message"]

    fresh_export = client.post(
        f"/record-exports/users/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert fresh_export.status_code == 200, fresh_export.text

    removed = client.delete(
        f"/projects/{project_id}/members/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert removed.status_code == 200, removed.text


def test_group_bulk_offboard_requires_export_fresher_than_attributed_records(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    source_headers, source_user_id = _register_user(client)
    group_id = client.post(
        "/groups",
        json={"name": "Stale export bulk offboarding"},
        headers=admin_auth_headers,
    ).json()["data"]["group_id"]
    project_id = client.post(
        "/projects",
        json={"name": "Stale export bulk project", "group_id": group_id},
        headers=admin_auth_headers,
    ).json()["data"]["project_id"]
    onboard = client.post(
        f"/groups/{group_id}/project-memberships",
        json={"user_id": source_user_id, "role": "contributor"},
        headers=admin_auth_headers,
    )
    assert onboard.status_code == 200
    _create_attributed_question(client, source_headers, project_id=project_id, label="early")
    early_export = client.post(
        f"/groups/{group_id}/record-exports/users/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert early_export.status_code == 200, early_export.text
    _create_attributed_question(client, source_headers, project_id=project_id, label="late")

    blocked = client.delete(
        f"/groups/{group_id}/project-memberships/{source_user_id}",
        headers=admin_auth_headers,
    )

    assert blocked.status_code == 422, blocked.text
    assert "Export or reassign" in blocked.json()["error"]["message"]

    fresh_export = client.post(
        f"/groups/{group_id}/record-exports/users/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert fresh_export.status_code == 200, fresh_export.text
    removed = client.delete(
        f"/groups/{group_id}/project-memberships/{source_user_id}",
        headers=admin_auth_headers,
    )
    assert removed.status_code == 200, removed.text
