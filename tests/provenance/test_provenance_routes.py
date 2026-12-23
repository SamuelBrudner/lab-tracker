from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from tests.provenance.helpers import node_by_id
from tests.support.project_graph import two_results


def _node_type_includes(node: dict[str, object], node_type: str) -> bool:
    node_types = node["@type"]
    if isinstance(node_types, list):
        return node_type in node_types
    return node_types == node_type


def _register_user(client: TestClient, username: str) -> tuple[str, str]:
    response = client.post(
        "/auth/register",
        json={"username": username, "password": "secret"},
    )
    assert response.status_code == 201
    data = response.json()["data"]
    return data["access_token"], data["user"]["user_id"]


def _create_committed_dataset_with_provenance(
    client: TestClient,
    headers: dict[str, str],
) -> tuple[str, str, str, str, str]:
    project_id = client.post(
        "/projects",
        json={"name": "Provenance project"},
        headers=headers,
    ).json()["data"]["project_id"]
    primary_question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Does provenance export preserve the dataset graph?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    secondary_question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "What secondary question should be linked?",
            "question_type": "descriptive",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    note_id = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "linked note",
        },
        headers=headers,
    ).json()["data"]["note_id"]
    session_id = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
        },
        headers=headers,
    ).json()["data"]["session_id"]
    dataset_id = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": primary_question_id,
            "secondary_question_ids": [secondary_question_id],
            "status": "committed",
            "commit_manifest": {
                "files": [{"path": "raw/data.csv", "checksum": "abc123", "size_bytes": 12}],
                "metadata": {"run": "7"},
                "nwb_metadata": {"Session Description": "baseline"},
                "bids_metadata": {"Name": "Example Dataset"},
                "note_ids": [note_id],
                "source_session_id": session_id,
            },
        },
        headers=headers,
    ).json()["data"]["dataset_id"]
    return project_id, dataset_id, primary_question_id, secondary_question_id, note_id


def test_dataset_provenance_route_exports_json_ld_graph(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    admin_user_id = client.get("/auth/me", headers=headers).json()["data"]["user_id"]
    _, supervisor_user_id = _register_user(
        client,
        f"provenance-supervisor-{uuid4().hex[:8]}",
    )
    _, dataset_id, primary_question_id, secondary_question_id, note_id = (
        _create_committed_dataset_with_provenance(client, headers)
    )
    supervision_response = client.post(
        "/supervision-edges",
        json={
            "supervisor_user_id": supervisor_user_id,
            "supervisee_user_id": admin_user_id,
            "started_at": "2020-01-01T00:00:00+00:00",
        },
        headers=headers,
    )
    assert supervision_response.status_code == 201

    dataset_response = client.get(f"/datasets/{dataset_id}", headers=headers)
    assert dataset_response.status_code == 200
    assert dataset_response.headers["content-type"].startswith("application/json")
    assert dataset_response.json()["data"]["dataset_id"] == dataset_id
    assert dataset_response.json()["data"]["commit_manifest"]["files"] == [
        {
            "file_id": None,
            "path": "raw/data.csv",
            "checksum": "abc123",
            "size_bytes": 12,
        }
    ]

    response = client.get(f"/datasets/{dataset_id}/provenance", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/ld+json")

    payload = response.json()
    dataset_iri = f"http://testserver/datasets/{dataset_id}"
    commit_iri = f"{dataset_iri}/provenance/commit"
    primary_question_link_iri = f"{dataset_iri}/provenance/question-links/{primary_question_id}"
    secondary_question_link_iri = f"{dataset_iri}/provenance/question-links/{secondary_question_id}"
    creator_iri = f"http://testserver/agents/{admin_user_id}"
    supervisor_iri = f"http://testserver/agents/{supervisor_user_id}"

    dataset_node = node_by_id(payload, dataset_iri)
    commit_node = node_by_id(payload, commit_iri)
    primary_question_link = node_by_id(payload, primary_question_link_iri)
    secondary_question_link = node_by_id(payload, secondary_question_link_iri)
    creator_node = node_by_id(payload, creator_iri)
    supervisor_node = node_by_id(payload, supervisor_iri)
    file_node = node_by_id(
        payload,
        f"{dataset_iri}/provenance/files/raw%2Fdata.csv",
    )

    assert dataset_node["@type"] == "lab:Dataset"
    assert dataset_node["wasGeneratedBy"] == {"@id": commit_iri}
    assert dataset_node["wasAttributedTo"] == {"@id": creator_iri}
    assert dataset_node["commitHash"]
    assert dataset_node["status"] == "committed"
    assert commit_node["used"] == [{"@id": f"{dataset_iri}/provenance/files/raw%2Fdata.csv"}]
    assert commit_node["metadata"] == {"run": "7"}
    assert commit_node["nwbMetadata"] == {"Session Description": "baseline"}
    assert commit_node["bidsMetadata"] == {"Name": "Example Dataset"}
    assert commit_node["note"] == [{"@id": f"http://testserver/notes/{note_id}"}]
    assert commit_node["sourceSession"]["@id"].startswith("http://testserver/sessions/")
    assert commit_node["questionLink"] == [
        {"@id": primary_question_link_iri},
        {"@id": secondary_question_link_iri},
    ]
    assert file_node["contentSize"] == 12
    assert primary_question_link["question"] == {
        "@id": f"http://testserver/questions/{primary_question_id}"
    }
    assert primary_question_link["role"] == "primary"
    assert secondary_question_link["question"] == {
        "@id": f"http://testserver/questions/{secondary_question_id}"
    }
    assert secondary_question_link["role"] == "secondary"
    assert _node_type_includes(creator_node, "prov:Person")
    assert creator_node["userId"] == admin_user_id
    assert creator_node["actedOnBehalfOf"] == {
        "@id": supervisor_iri,
        "supervisionStartedAt": "2020-01-01T00:00:00+00:00",
    }
    assert _node_type_includes(supervisor_node, "prov:Person")


def test_dataset_route_accepts_external_artifact_manifest_without_files(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "External artifact project"},
        headers=headers,
    ).json()["data"]["project_id"]
    question_id = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Can the large acquisition run be tracked by URI?",
            "question_type": "descriptive",
            "status": "active",
        },
        headers=headers,
    ).json()["data"]["question_id"]
    artifact = {
        "kind": "entity",
        "source_system": "s3",
        "uri": "s3://lab-bucket/acquisitions/run-001/manifest.json",
        "content_hash": "sha256:manifest001",
        "metadata": {"file_count": 12, "total_size_bytes": 1024},
    }

    response = client.post(
        "/datasets",
        json={
            "project_id": project_id,
            "primary_question_id": question_id,
            "status": "committed",
            "commit_manifest": {"external_artifacts": [artifact]},
        },
        headers=headers,
    )

    assert response.status_code == 201
    dataset = response.json()["data"]
    assert dataset["status"] == "committed"
    assert dataset["commit_manifest"]["files"] == []
    # The response carries the optional store field-form keys (null for a
    # non-store reference) alongside the posted fields.
    assert dataset["commit_manifest"]["external_artifacts"] == [
        {**artifact, "store_name": None, "locator": None}
    ]


def test_analysis_provenance_route_exports_related_entities(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id, dataset_id, _, _, _ = _create_committed_dataset_with_provenance(client, headers)
    run = {
        "kind": "activity",
        "source_system": "mlflow",
        "uri": "mlflow://experiments/fly/runs/run-001",
        "content_hash": "sha256:run001",
        "metadata": {"run_name": "gain-fit"},
    }

    analysis_id = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-1",
            "code_version": "v1",
            "external_artifacts": [run],
        },
        headers=headers,
    ).json()["data"]["analysis_id"]
    commit_response = client.post(
        f"/analyses/{analysis_id}/commit",
        json={"environment_hash": "env-1"},
        headers=headers,
    )
    assert commit_response.status_code == 200
    claim_id = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Signal is stable",
            "confidence": 0.8,
            "status": "supported",
            "supported_by_dataset_ids": [dataset_id],
            "supported_by_analysis_ids": [analysis_id],
        },
        headers=headers,
    ).json()["data"]["claim_id"]
    viz_id = client.post(
        "/visualizations",
        json={
            "analysis_id": analysis_id,
            "viz_type": "line",
            "file_path": "figs/signal.png",
            "related_claim_ids": [claim_id],
        },
        headers=headers,
    ).json()["data"]["viz_id"]

    analysis_response = client.get(f"/analyses/{analysis_id}", headers=headers)
    assert analysis_response.status_code == 200
    assert analysis_response.headers["content-type"].startswith("application/json")
    assert analysis_response.json()["data"]["analysis_id"] == analysis_id

    response = client.get(f"/analyses/{analysis_id}/provenance", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/ld+json")

    payload = response.json()
    analysis_iri = f"http://testserver/analyses/{analysis_id}"
    dataset_iri = f"http://testserver/datasets/{dataset_id}"
    claim_iri = f"http://testserver/claims/{claim_id}"
    viz_iri = f"http://testserver/visualizations/{viz_id}"

    analysis_node = node_by_id(payload, analysis_iri)
    dataset_node = node_by_id(payload, dataset_iri)
    claim_node = node_by_id(payload, claim_iri)
    viz_node = node_by_id(payload, viz_iri)
    run_node = node_by_id(payload, run["uri"])
    agent_node = node_by_id(payload, analysis_node["wasAssociatedWith"]["@id"])

    assert analysis_node["@type"] == "lab:Analysis"
    assert analysis_node["used"] == [{"@id": dataset_iri}]
    assert analysis_node["wasInformedBy"] == [{"@id": run["uri"]}]
    assert analysis_node["methodHash"] == "method-1"
    assert analysis_node["codeVersion"] == "v1"
    assert analysis_node["environmentHash"] == "env-1"
    assert analysis_node["status"] == "committed"
    assert analysis_node["executedAt"]
    assert agent_node["@type"] == "prov:Person"
    assert agent_node["userId"]
    assert run_node["@type"] == "prov:Activity"
    assert run_node["externalSourceSystem"] == "mlflow"
    assert run_node["externalContentHash"] == "sha256:run001"
    assert dataset_node["wasAttributedTo"] == {"@id": agent_node["@id"]}
    assert claim_node["supportsDataset"] == [{"@id": dataset_iri}]
    assert claim_node["supportsAnalysis"] == [{"@id": analysis_iri}]
    assert claim_node["wasAttributedTo"] == {"@id": agent_node["@id"]}
    assert viz_node["wasGeneratedBy"] == {"@id": analysis_iri}
    assert viz_node["wasAttributedTo"] == {"@id": agent_node["@id"]}
    assert viz_node["relatedClaim"] == [{"@id": claim_iri}]


def test_claim_provenance_route_exports_full_ancestry(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id, dataset_id, primary_question_id, _, _ = _create_committed_dataset_with_provenance(
        client, headers
    )

    def add_dataset(path: str) -> str:
        created = client.post(
            "/datasets",
            json={
                "project_id": project_id,
                "primary_question_id": primary_question_id,
                "status": "committed",
                "commit_manifest": {"files": [{"path": path, "checksum": f"sum-{path}"}]},
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        return created.json()["data"]["dataset_id"]

    second_id = add_dataset("second.csv")
    add_dataset("unrelated.csv")
    analysis_id = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id, second_id],
            "method_hash": "method-claim",
            "code_version": "git:claim",
            "environment_hash": "env-claim",
            "status": "committed",
        },
        headers=headers,
    ).json()["data"]["analysis_id"]
    claim_id = client.post(
        "/claims",
        json={
            "project_id": project_id,
            "statement": "Claim ancestry is complete",
            "confidence": 90,
            "status": "supported",
            "supported_by_analysis_ids": [analysis_id],
            "answers_question_ids": [primary_question_id],
        },
        headers=headers,
    ).json()["data"]["claim_id"]

    response = client.get(f"/claims/{claim_id}/provenance", headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/ld+json")
    payload = response.json()

    claim_iri = f"http://testserver/claims/{claim_id}"
    analysis_iri = f"http://testserver/analyses/{analysis_id}"
    dataset_iri = f"http://testserver/datasets/{dataset_id}"
    question_iri = f"http://testserver/questions/{primary_question_id}"

    claim_node = node_by_id(payload, claim_iri)
    analysis_node = node_by_id(payload, analysis_iri)
    dataset_node = node_by_id(payload, dataset_iri)
    question_node = node_by_id(payload, question_iri)

    assert claim_node["supportsAnalysis"] == [{"@id": analysis_iri}]
    assert claim_node["answersQuestion"] == [{"@id": question_iri}]
    direct = client.get(f"/analyses/{analysis_id}/provenance", headers=headers)
    assert direct.status_code == 200, direct.text
    expected_inputs = sorted([dataset_iri, f"http://testserver/datasets/{second_id}"])
    for activity in (analysis_node, node_by_id(direct.json(), analysis_iri)):
        assert sorted(item["@id"] for item in activity["used"]) == expected_inputs
    assert analysis_node["codeVersion"] == "git:claim"
    assert analysis_node["environmentHash"] == "env-claim"
    assert dataset_node["commitHash"]
    assert question_node["text"] == "Does provenance export preserve the dataset graph?"


def test_provenance_routes_require_authentication(client: TestClient):
    dataset_id = uuid4()
    analysis_id = uuid4()
    claim_id = uuid4()

    dataset_response = client.get(f"/datasets/{dataset_id}/provenance")
    analysis_response = client.get(f"/analyses/{analysis_id}/provenance")
    claim_response = client.get(f"/claims/{claim_id}/provenance")

    assert dataset_response.status_code == 401
    assert analysis_response.status_code == 401
    assert claim_response.status_code == 401


def test_provenance_routes_return_not_found_for_missing_resources(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    dataset_id = uuid4()
    analysis_id = uuid4()
    claim_id = uuid4()

    dataset_response = client.get(f"/datasets/{dataset_id}/provenance", headers=headers)
    analysis_response = client.get(f"/analyses/{analysis_id}/provenance", headers=headers)
    claim_response = client.get(f"/claims/{claim_id}/provenance", headers=headers)

    assert dataset_response.status_code == 404
    assert analysis_response.status_code == 404
    assert claim_response.status_code == 404


def test_instance_base_url_roots_provenance_identifiers(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    _, dataset_id, _, _, _ = _create_committed_dataset_with_provenance(client, headers)
    canonical = "https://lab.example.org/tracker"

    settings = client.app.state.settings
    original = settings.base_url
    settings.base_url = canonical
    try:
        document = client.get(f"/datasets/{dataset_id}/provenance", headers=headers).json()
    finally:
        settings.base_url = original

    assert document["@context"]["lab"] == f"{canonical}/terms#"
    dataset_node = node_by_id(document, f"{canonical}/datasets/{dataset_id}")
    assert dataset_node["@type"] == "lab:Dataset"
    for node in document["@graph"]:
        node_id = node["@id"]
        assert not node_id.startswith("http://testserver"), node_id


def test_unset_instance_base_url_falls_back_to_request_host(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    _, dataset_id, _, _, _ = _create_committed_dataset_with_provenance(client, headers)

    document = client.get(f"/datasets/{dataset_id}/provenance", headers=headers).json()

    node_by_id(document, f"http://testserver/datasets/{dataset_id}")


def _walk_keys(value: object, keys: set[str], json_terms: set[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            keys.add(key)
            if key not in json_terms:  # @json values hold user data, not vocabulary
                _walk_keys(child, keys, json_terms)
    elif isinstance(value, list):
        for child in value:
            _walk_keys(child, keys, json_terms)


def test_documents_emit_only_bare_registry_keys(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    """Every emitted key is colon-free and declared in the vocabulary registry."""
    from lab_tracker.vocabulary import TERMS

    headers = admin_auth_headers
    _, dataset_id, _, _, _ = _create_committed_dataset_with_provenance(client, headers)
    document = client.get(f"/datasets/{dataset_id}/provenance", headers=headers).json()

    known = {term.name for term in TERMS}
    json_terms = {term.name for term in TERMS if term.is_json}
    jsonld_keywords = {"@context", "@graph", "@id", "@type"}
    emitted: set[str] = set()
    _walk_keys(document["@graph"], emitted, json_terms)
    for key in emitted - jsonld_keywords:
        assert ":" not in key, key
        assert key in known, key

    deprecated = {term.name for term in TERMS if term.deprecated_alias_of is not None}
    assert not emitted & deprecated


def test_resource_uri_content_negotiates_to_the_provenance_document(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    """The @id of a dataset dereferences to the same JSON-LD document."""
    headers = admin_auth_headers
    _, dataset_id, _, _, _ = _create_committed_dataset_with_provenance(client, headers)

    negotiated = client.get(
        f"/datasets/{dataset_id}",
        headers={**headers, "Accept": "application/ld+json"},
    )
    assert negotiated.status_code == 200
    assert negotiated.headers["content-type"].startswith("application/ld+json")
    provenance = client.get(f"/datasets/{dataset_id}/provenance", headers=headers)
    assert negotiated.json() == provenance.json()


def test_records_honor_format_preferences_and_exclusions(client, admin_auth_headers):
    headers = admin_auth_headers
    _, record, _ = two_results(client, headers)
    for collection, key in [
        ("datasets", "dataset_id"),
        ("analyses", "analysis_id"),
        ("claims", "claim_id"),
    ]:
        path = f"/{collection}/{record[key]}"
        for accept in (
            "application/json, application/ld+json;q=0",
            "application/json, application/ld+json;q=0.3",
            "application/*, application/ld+json;q=0",
        ):
            response = client.get(path, headers={**headers, "Accept": accept})
            assert response.headers["content-type"].startswith("application/json")
            assert response.json()["data"][key] == record[key]

        graph = client.get(
            path, headers={**headers, "Accept": "application/json;q=0, APPLICATION/LD+JSON"}
        )
        assert graph.headers["content-type"].startswith("application/ld+json")
        assert graph.json() == client.get(path + "/provenance", headers=headers).json()


def test_record_links_match_their_nodes_on_the_configured_public_server(
    client, admin_auth_headers, monkeypatch
):
    _, record, _ = two_results(client, admin_auth_headers)
    canonical = "https://lab.example.org"
    monkeypatch.setattr(client.app.state.settings, "base_url", canonical)
    for collection, key in (
        ("datasets", "dataset_id"),
        ("analyses", "analysis_id"),
        ("claims", "claim_id"),
    ):
        path = f"/{collection}/{record[key]}"
        response = client.get(path, headers=admin_auth_headers)
        assert response.status_code == 200, response.text
        envelope = response.json()
        assert envelope["data"][key] == record[key]
        assert envelope["meta"]["iri"] == canonical + path
        provenance = client.get(path + "/provenance", headers=admin_auth_headers)
        assert provenance.status_code == 200, provenance.text
        node_by_id(provenance.json(), envelope["meta"]["iri"])


# --- Sidecars carry the story around the record (m11) ---


def test_dataset_provenance_route_includes_linked_question_text_and_exploration_nodes(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id, dataset_id, primary_question_id, _, _ = (
        _create_committed_dataset_with_provenance(client, headers)
    )
    decision = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "node_type": "decision",
            "title": "Record the baseline at 200 Hz",
            "target": {"entity_type": "dataset", "entity_id": dataset_id},
            "choice": "200 Hz",
            "alternatives_considered": ["100 Hz"],
            "rationale": "Turning bouts last under 50 ms.",
        },
        headers=headers,
    )
    assert decision.status_code == 201, decision.text
    decision_id = decision.json()["data"]["node_id"]
    pivot = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "node_type": "pivot",
            "title": "Back off to 100 Hz",
            "target": {"entity_type": "question", "entity_id": primary_question_id},
            "trigger": "The photodiode saturated within a second at 200 Hz.",
            "rationale": "Drop the gain before raising the rate.",
            "invalidates_node_id": decision_id,
        },
        headers=headers,
    )
    assert pivot.status_code == 201, pivot.text
    dead_end_id = pivot.json()["data"]["node_id"]
    unrelated = client.post(
        "/exploration-nodes",
        json={
            "project_id": project_id,
            "node_type": "decision",
            "title": "Unrelated to this dataset",
            "target": {"entity_type": "question", "entity_id": primary_question_id},
            "choice": "Leave it",
            "alternatives_considered": ["Change it"],
            "rationale": "Not tied to this dataset.",
        },
        headers=headers,
    )
    assert unrelated.status_code == 201, unrelated.text

    response = client.get(f"/datasets/{dataset_id}/provenance", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()

    question_node = node_by_id(payload, f"http://testserver/questions/{primary_question_id}")
    assert question_node["@type"] == "lab:ResearchQuestion"
    assert question_node["text"] == "Does provenance export preserve the dataset graph?"
    decision_node = node_by_id(payload, f"http://testserver/exploration-nodes/{decision_id}")
    assert decision_node["target"]["@id"] == f"http://testserver/datasets/{dataset_id}"
    # The pivot reaches the dataset through the decision it invalidates.
    dead_end_node = node_by_id(payload, f"http://testserver/exploration-nodes/{dead_end_id}")
    assert dead_end_node["invalidates"] == {
        "@id": f"http://testserver/exploration-nodes/{decision_id}"
    }
    exported_ids = {node["@id"] for node in payload["@graph"]}
    assert f"http://testserver/exploration-nodes/{unrelated.json()['data']['node_id']}" not in (
        exported_ids
    )


def test_analysis_provenance_route_includes_goal_links(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id, dataset_id, _, _, _ = _create_committed_dataset_with_provenance(client, headers)
    analysis_id = client.post(
        "/analyses",
        json={
            "project_id": project_id,
            "dataset_ids": [dataset_id],
            "method_hash": "method-goal",
            "code_version": "git:goal",
            "status": "committed",
        },
        headers=headers,
    ).json()["data"]["analysis_id"]
    goal = client.post(
        "/goals",
        json={
            "project_id": project_id,
            "goal_type": "paper",
            "title": "Turning paper",
            "links": [
                {
                    "entity_type": "analysis",
                    "entity_id": analysis_id,
                    "relation": "supporting_evidence",
                    "link_status": "committed",
                }
            ],
        },
        headers=headers,
    )
    assert goal.status_code == 201, goal.text
    goal_id = goal.json()["data"]["goal_id"]

    goal_iri = f"http://testserver/goals/{goal_id}"
    (original,) = goal.json()["data"]["links"]
    for decision in ("committed", "dropped"):
        if decision == "dropped":
            changed = client.patch(
                f"/goals/{goal_id}/links/{original['link_id']}",
                json={"link_status": decision},
                headers=headers,
            )
            assert changed.status_code == 200, changed.text
        (saved,) = client.get(f"/goals/{goal_id}", headers=headers).json()["data"]["links"]
        assert saved["link_status"] == decision
        response = client.get(f"/analyses/{analysis_id}/provenance", headers=headers)
        assert response.status_code == 200, response.text
        payload = response.json()
        goal_node = node_by_id(payload, goal_iri)
        assert goal_node["@type"] == "lab:Goal"
        assert goal_node["text"] == "Turning paper"
        (link,) = [node for node in payload["@graph"] if node.get("@type") == "lab:GoalLink"]
        assert link["goalLink"] == {"@id": goal_iri}
        assert link["target"]["@id"] == f"http://testserver/analyses/{analysis_id}"
        assert link["role"] == saved["relation"] == "supporting_evidence"
        assert link["status"] == decision
        assert {"@id": f"lab:goalLinkStatus/{decision}"} in link["classifiedAs"]


def test_claim_provenance_route_embeds_curation_of_ai_accepted_claim(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    import json

    from tests.support.drafts import me_user_id as _me_user_id
    from tests.support.drafts import upload_image_note as _image_note
    from tests.support.drafts_providers import FakeDraftClient

    headers = admin_auth_headers
    project_id = client.post(
        "/projects", json={"name": "Curated claim"}, headers=headers
    ).json()["data"]["project_id"]
    note_id = _image_note(client, headers, project_id)
    client.app.state.graph_draft_client_factory = lambda settings: FakeDraftClient(
        {
            "summary": "One claim was drafted from the whiteboard.",
            "uncertain_fields": [],
            "clarification_requests": [],
            "operations": [
                {
                    "client_ref": "claim",
                    "op": "create",
                    "entity_type": "claim",
                    "semantic_type": "create_entity",
                    "target_entity_id": None,
                    "payload_json": json.dumps(
                        {
                            "project_id": project_id,
                            "statement": "The odor pulse increases turning.",
                            "confidence": 70,
                            "status": "proposed",
                        }
                    ),
                    "rationale": "The whiteboard states the effect as a finding.",
                    "confidence": 0.9,
                    "source_refs": [],
                }
            ],
        }
    )
    draft = client.post(f"/notes/{note_id}/graph-drafts", headers=headers)
    assert draft.status_code == 201, draft.text
    change_set_id = draft.json()["data"]["change_set_id"]
    operation = draft.json()["data"]["operations"][0]
    accepted = client.patch(
        f"/graph-drafts/{change_set_id}/operations/{operation['operation_id']}",
        json={
            "payload": operation["payload"],
            "status": "accepted",
            "review_note": "Matches the rig log.",
        },
        headers=headers,
    )
    assert accepted.status_code == 200, accepted.text
    committed = client.post(
        f"/graph-drafts/{change_set_id}/commit",
        json={"message": "commit the claim"},
        headers=headers,
    )
    assert committed.status_code == 200, committed.text
    claim_id = committed.json()["data"]["operations"][0]["result_entity_id"]
    assert claim_id

    response = client.get(f"/claims/{claim_id}/provenance", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    claim_node = node_by_id(payload, f"http://testserver/claims/{claim_id}")
    acceptor = _me_user_id(client, headers)
    assert claim_node["acceptanceMode"] == "human_selected"
    assert {"@id": "lab:acceptanceMode/human_selected"} in claim_node["classifiedAs"]
    assert claim_node["acceptedBy"] == {"@id": f"http://testserver/agents/{acceptor}"}
    assert claim_node["acceptedAt"]
    assert claim_node["proposalRationale"] == "The whiteboard states the effect as a finding."
    assert claim_node["proposalConfidence"] == 0.9
    assert claim_node["reviewNote"] == "Matches the rig log."
    assert claim_node["changeSet"] == {"@id": f"http://testserver/graph-drafts/{change_set_id}"}
    acceptor_node = node_by_id(payload, f"http://testserver/agents/{acceptor}")
    assert _node_type_includes(acceptor_node, "prov:Person")
