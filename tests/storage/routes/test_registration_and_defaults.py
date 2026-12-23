from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from lab_tracker.artifact_resolution import (
    HttpResolver,
    ResolverRegistry,
)
from lab_tracker.models import StoreKind
from lab_tracker.outbound_http import OutboundHttpPolicy
from lab_tracker.sqlalchemy_repository_parts.data_stores import (
    SQLAlchemyDataStoreRepository,
)
from tests.storage.routes.helpers import (
    create_group,
    create_project,
    seed_legacy_data_store,
    store_payload,
)
from tests.support.api import TEST_STORE_AUTHORITY_GRANT_ID
from tests.support.artifacts import create_dataset_with_artifact, install_local_registry, sha256
from tests.support.http import (
    FakeAddressResolver,
    FakeHttpResponse,
    FakeSafeHttpClient,
)


def _create_project_in_group(
    client: TestClient, headers: dict[str, str], name: str, group_id: str
) -> str:
    response = client.post(
        "/projects", json={"name": name, "group_id": group_id}, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["project_id"]


def _store_authority_denied_body() -> dict[str, object]:
    return {
        "error": {
            "code": "store_authority_denied",
            "message": "Data store authority is unavailable.",
            "issues": None,
        }
    }


def test_store_registration_without_an_operator_grant_leaves_no_store(
    client, admin_auth_headers
):
    project = create_project(client, admin_auth_headers, "No operator grant")
    response = client.post(
        "/data-stores", json=store_payload(project), headers=admin_auth_headers
    )
    assert response.status_code == 403
    assert response.json() == _store_authority_denied_body()

    stores = client.get(
        "/data-stores", params={"project_id": project}, headers=admin_auth_headers
    )
    assert stores.status_code == 200
    assert stores.json()["data"] == []


@pytest.mark.usefixtures("store_grant")
def test_create_and_get_data_store(client, admin_auth_headers):
    project_id = create_project(client, admin_auth_headers, "Store project")

    created = client.post(
        "/data-stores", json=store_payload(project_id), headers=admin_auth_headers
    )
    assert created.status_code == 201, created.text
    body = created.json()["data"]
    assert body["name"] == "lab-onedrive"
    assert body["kind"] == "onedrive"
    assert body["is_default"] is True
    assert body["authority_grant_id"] == TEST_STORE_AUTHORITY_GRANT_ID
    assert body["authority_grant_fingerprint"].startswith("sag-v1-sha256:")
    # capabilities defaulted from kind
    assert "bytes_by_path" in body["capabilities"]
    store_id = body["store_id"]

    fetched = client.get(f"/data-stores/{store_id}", headers=admin_auth_headers)
    assert fetched.status_code == 200
    assert fetched.json()["data"] == body


def test_legacy_unbound_store_remains_list_and_get_readable(
    client,
    admin_auth_headers,
):
    project_id = create_project(
        client,
        admin_auth_headers,
        "Legacy unbound metadata",
    )
    store_id = seed_legacy_data_store(
        client,
        project_id=project_id,
        name="legacy-unbound-http",
        kind=StoreKind.HTTP,
        root="https://legacy.example.test/metadata-only",
    )

    fetched = client.get(
        f"/data-stores/{store_id}",
        headers=admin_auth_headers,
    )
    listed = client.get(
        "/data-stores",
        params={"project_id": project_id},
        headers=admin_auth_headers,
    )

    assert fetched.status_code == 200, fetched.text
    fetched_store = fetched.json()["data"]
    assert fetched_store["store_id"] == store_id
    assert fetched_store["authority_grant_id"] is None
    assert fetched_store["authority_grant_fingerprint"] is None
    assert listed.status_code == 200, listed.text
    [listed_store] = listed.json()["data"]
    assert listed_store == fetched_store


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize(
    "capabilities",
    (
        [],
        ["bytes_by_path", "bytes_by_path"],
    ),
)
def test_create_data_store_returns_one_opaque_denial_for_missing_unknown_and_bad_caps(
    client,
    admin_auth_headers,
    capabilities,
):
    project_id = create_project(client, admin_auth_headers, "Denied store authority")
    baseline = store_payload(
        project_id,
        name="denied-authority",
        kind="http",
        root="https://files.example.test/base",
        is_default=False,
        capabilities=capabilities,
    )
    candidates = (
        {key: value for key, value in baseline.items() if key != "authority_grant_id"},
        {**baseline, "authority_grant_id": "unknown-authority"},
        baseline,
    )

    for payload in candidates:
        response = client.post(
            "/data-stores",
            json=payload,
            headers=admin_auth_headers,
        )
        assert response.status_code == 403
        assert response.json() == _store_authority_denied_body()

    listed = client.get(
        "/data-stores",
        params={"project_id": project_id},
        headers=admin_auth_headers,
    )
    assert listed.status_code == 200
    assert listed.json()["data"] == []


@pytest.mark.usefixtures("store_grant")
def test_create_data_store_defaults_capabilities_for_s3(client, admin_auth_headers):
    project_id = create_project(client, admin_auth_headers, "S3 project")
    payload = store_payload(
        project_id,
        name="s3-archive",
        kind="s3",
        root="/lab-archive",
        is_default=False,
    )

    created = client.post("/data-stores", json=payload, headers=admin_auth_headers)

    assert created.status_code == 201
    caps = created.json()["data"]["capabilities"]
    assert "versioned_snapshot" in caps


@pytest.mark.usefixtures("store_grant")
def test_switching_default_store_leaves_other_projects_unchanged(client, admin_auth_headers):
    project = create_project(client, admin_auth_headers, "First project")
    other = create_project(client, admin_auth_headers, "Second project")

    def add_default(project_id, name):
        created = client.post(
            "/data-stores",
            json=store_payload(project_id, name=name, root=f"/{name}"),
            headers=admin_auth_headers,
        )
        assert created.status_code == 201, created.text
        return created.json()["data"]["store_id"]

    def selected(project_id):
        listing = client.get(
            "/data-stores", params={"project_id": project_id}, headers=admin_auth_headers
        )
        assert listing.status_code == 200
        return [item["store_id"] for item in listing.json()["data"] if item["is_default"]]

    original = add_default(project, "original")
    independent = add_default(other, "independent")
    assert selected(project) == [original]
    assert selected(other) == [independent]
    replacement = add_default(project, "replacement")
    assert selected(project) == [replacement]
    assert selected(other) == [independent]


@pytest.mark.usefixtures("store_grant")
@pytest.mark.parametrize("project_first", [False, True])
def test_project_default_overrides_inherited_store_only_in_that_project(
    client, admin_auth_headers, project_first
):
    headers = admin_auth_headers
    group = create_group(client, headers, "Shared stores")
    east = _create_project_in_group(client, headers, "East", group)
    west = _create_project_in_group(client, headers, "West", group)

    def add(name, **scope):
        response = client.post(
            "/data-stores",
            headers=headers,
            json={
                **scope,
                "name": name,
                "kind": "s3",
                "root": "/" + name,
                "is_default": True,
                "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
            },
        )
        assert response.status_code == 201, response.text

    def defaults(**scope):
        listing = client.get("/data-stores", params=scope, headers=headers)
        assert listing.status_code == 200
        return [row["name"] for row in listing.json()["data"] if row["is_default"]]

    if project_first:
        add("local", project_id=east)
    add("shared", group_id=group)
    if not project_first:
        assert defaults(project_id=east) == ["shared"]
        add("local", project_id=east)
    assert defaults(project_id=east) == ["local"]
    assert defaults(project_id=west) == ["shared"]
    add("replacement", group_id=group)
    assert defaults(group_id=group) == ["replacement"]
    assert defaults(project_id=east) == ["local"]
    assert defaults(project_id=west) == ["replacement"]


@pytest.mark.usefixtures("store_grant")
def test_list_data_stores_scoped_to_project(client, admin_auth_headers):
    project_id = create_project(client, admin_auth_headers, "List project")
    client.post(
        "/data-stores", json=store_payload(project_id), headers=admin_auth_headers
    )
    client.post(
        "/data-stores",
        json=store_payload(
            project_id,
            name="s3-archive",
            kind="s3",
            root="/archive",
            is_default=False,
        ),
        headers=admin_auth_headers,
    )

    listed = client.get(
        "/data-stores", params={"project_id": project_id}, headers=admin_auth_headers
    )
    assert listed.status_code == 200
    names = {item["name"] for item in listed.json()["data"]}
    assert names == {"lab-onedrive", "s3-archive"}
    ids = [item["store_id"] for item in listed.json()["data"]]
    assert len(set(ids)) == 2
    for offset in range(3):
        page = client.get(
            "/data-stores",
            params={"project_id": project_id, "limit": 1, "offset": offset},
            headers=admin_auth_headers,
        ).json()
        assert page["meta"]["total"] == 2
        assert [item["store_id"] for item in page["data"]] == ids[offset : offset + 1]


@pytest.mark.usefixtures("store_grant")
def test_duplicate_store_name_in_project_conflicts(client, admin_auth_headers):
    project_id = create_project(client, admin_auth_headers, "Dup project")
    first = client.post(
        "/data-stores", json=store_payload(project_id), headers=admin_auth_headers
    )
    assert first.status_code == 201

    duplicate = client.post(
        "/data-stores",
        json=store_payload(project_id, root="/elsewhere"),
        headers=admin_auth_headers,
    )
    assert duplicate.status_code == 409


@pytest.mark.usefixtures("store_grant")
def test_group_store_inherited_by_project_listing(client, admin_auth_headers):
    group_id = create_group(client, admin_auth_headers, "Lab group")
    project_id = _create_project_in_group(client, admin_auth_headers, "Member project", group_id)

    created = client.post(
        "/data-stores",
        json={
            "group_id": group_id,
            "name": "lab-shared-s3",
            "kind": "s3",
            "root": "/lab-shared",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert created.status_code == 201, created.text

    # The project lists the inherited group store as part of its effective set.
    listed = client.get(
        "/data-stores", params={"project_id": project_id}, headers=admin_auth_headers
    )
    assert listed.status_code == 200
    names = {item["name"] for item in listed.json()["data"]}
    assert "lab-shared-s3" in names


@pytest.mark.usefixtures("store_grant")
def test_inherited_group_local_store_fails_closed_until_bead_63_5(
    client,
    admin_auth_headers,
    tmp_path,
):
    data = b"shared lab object"
    (tmp_path / "exp").mkdir()
    (tmp_path / "exp" / "x.txt").write_bytes(data)
    install_local_registry(client, tmp_path)

    group_id = create_group(client, admin_auth_headers, "Resolving lab")
    project_id = _create_project_in_group(client, admin_auth_headers, "Lab project", group_id)
    created = client.post(
        "/data-stores",
        json={
            "group_id": group_id,
            "name": "lab-fs",
            "kind": "local_fs",
            "root": str(tmp_path),
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert created.status_code == 201, created.text
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        uri="store://lab-fs/exp/x.txt",
        source_system="store",
        content_hash=sha256(data),
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    # Candidate selection still sees the inherited group store, but registered
    # store use remains closed until grant revalidation and retained local
    # authority land.
    assert body["status"] == "unresolved"
    assert body["source_system"] == "store"
    assert body["uri"] == "store://[redacted]"
    assert body["content_base64"] is None
    assert body["detail"] == "Store artifact could not be resolved."


@pytest.mark.usefixtures("store_grant")
def test_project_store_shadows_same_name_inherited_group_store(
    client,
    admin_auth_headers,
    monkeypatch,
):
    group_id = create_group(client, admin_auth_headers, "Shadowed store group")
    project_id = _create_project_in_group(
        client,
        admin_auth_headers,
        "Shadowing project",
        group_id,
    )
    group_store = client.post(
        "/data-stores",
        json={
            "group_id": group_id,
            "name": "shared-name",
            "kind": "http",
            "root": "https://group-secret.example.test/base",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    project_store = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "name": "shared-name",
            "kind": "http",
            "root": "https://project-secret.example.test/base",
            "authority_grant_id": TEST_STORE_AUTHORITY_GRANT_ID,
        },
        headers=admin_auth_headers,
    )
    assert group_store.status_code == 201, group_store.text
    assert project_store.status_code == 201, project_store.text
    project_store_id = project_store.json()["data"]["store_id"]
    payload = b"project store bytes"
    dataset_id = create_dataset_with_artifact(
        client,
        admin_auth_headers,
        project_id=project_id,
        uri="store://shared-name/secret.bin",
        source_system="store",
        content_hash=sha256(payload),
    )
    # Pin the DNS and transport seams so the assertions below prove which
    # registered root was dispatched against, and so the suite never emits a
    # real lookup for either *-secret.example.test name.
    dns = FakeAddressResolver({"project-secret.example.test": ["93.184.216.34"]})
    http_client = FakeSafeHttpClient((FakeHttpResponse(chunks=(payload,)),))
    client.app.state.resolver_registry = ResolverRegistry(
        [
            HttpResolver(
                policy=OutboundHttpPolicy(address_resolver=dns),
                client=http_client,
            )
        ]
    )
    original_get_by_name = SQLAlchemyDataStoreRepository.get_by_name
    selected_store_ids: list[str] = []

    def tracked_get_by_name(self, selected_project_id, name):  # noqa: ANN001, ANN202
        selected = original_get_by_name(self, selected_project_id, name)
        if selected is not None:
            selected_store_ids.append(str(selected.store_id))
        return selected

    monkeypatch.setattr(
        SQLAlchemyDataStoreRepository,
        "get_by_name",
        tracked_get_by_name,
    )

    response = client.post(
        "/external-artifacts/resolve",
        json={"entity_type": "dataset", "entity_id": dataset_id},
        headers=admin_auth_headers,
    )

    assert response.status_code == 200, response.text
    # Exact own-store shadowing: only the project row is ever selected, and the
    # same-named inherited group store is never consulted as a fallback.
    assert selected_store_ids == [project_store_id]
    # The dispatched host is the project store's root, never the group's, so
    # shadowing held all the way through to the outbound boundary.
    assert dns.calls == [("project-secret.example.test", 443)]
    assert http_client.calls[0][1].absolute_url == (
        "https://project-secret.example.test/base/secret.bin"
    )
    body = response.json()["data"]
    assert body["status"] == "verified"
    assert body["source_system"] == "store"
    # The caller's own logical store URI round-trips; no server-side registered
    # root, endpoint, credential, scope, or grant material joins it.
    assert body["uri"] == "store://shared-name/secret.bin"
    assert body["detail"] is None
    assert "group-secret" not in response.text
    assert "project-secret" not in response.text


def test_create_group_store_requires_group_owner(client, scoped_project_member, admin_auth_headers):
    group_id = create_group(client, admin_auth_headers, "Owned lab")

    # The scoped member is not a member/owner of this group.
    response = client.post(
        "/data-stores",
        json={"group_id": group_id, "name": "lab-fs", "kind": "s3", "root": "s3://x"},
        headers=scoped_project_member.member_headers,
    )
    assert response.status_code == 403


def test_create_data_store_requires_exactly_one_scope(client, admin_auth_headers):
    project_id = create_project(client, admin_auth_headers, "Scope project")

    neither = client.post(
        "/data-stores",
        json={"name": "x", "kind": "s3", "root": "s3://x"},
        headers=admin_auth_headers,
    )
    assert neither.status_code == 422

    both = client.post(
        "/data-stores",
        json={
            "project_id": project_id,
            "group_id": project_id,
            "name": "x",
            "kind": "s3",
            "root": "s3://x",
        },
        headers=admin_auth_headers,
    )
    assert both.status_code == 422
