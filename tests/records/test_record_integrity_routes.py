"""Saved records and linked evidence as seen through the public HTTP API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def http(client: TestClient, admin_auth_headers: dict[str, str]) -> TestClient:
    client.headers.update(admin_auth_headers)
    return client


def _post(http: TestClient, path: str, **fields: object) -> dict:
    response = http.post(path, json=fields)
    assert response.is_success, response.text
    return response.json()["data"]


@pytest.fixture
def project(http: TestClient) -> str:
    return _post(http, "/projects", name="Evidence history")["project_id"]


@pytest.fixture
def question(http: TestClient, project: str) -> str:
    return _post(
        http,
        "/questions",
        project_id=project,
        text="Did the count rise?",
        question_type="descriptive",
        status="active",
    )["question_id"]


def _artifact(revision: str) -> dict:
    return {
        "source_system": "s3",
        "uri": "s3://archive/current.csv",
        "content_hash": f"sha256:{revision}",
    }


@pytest.fixture
def analysis(http: TestClient, project: str, question: str) -> str:
    dataset = _post(
        http,
        "/datasets",
        project_id=project,
        primary_question_id=question,
        status="committed",
        commit_manifest={"external_artifacts": [_artifact("input")]},
    )
    return _post(
        http,
        "/analyses",
        project_id=project,
        dataset_ids=[dataset["dataset_id"]],
        method_hash="method",
        code_version="v1",
        external_artifacts=[_artifact("run")],
    )["analysis_id"]


def test_preregistration_dates_the_current_prediction(http, project, question):
    claims = [
        _post(
            http,
            "/claims",
            project_id=project,
            statement=statement,
            confidence=70,
            answers_question_ids=[question],
        )["claim_id"]
        for statement in ("Early draft", "Rises", "Stable")
    ]
    early, late, unchanged = [f"/claims/{key}" for key in claims]
    assert http.patch(early, json={"statement": "Rises sharply"}).is_success
    _post(
        http,
        "/datasets",
        project_id=project,
        primary_question_id=question,
        status="committed",
        commit_manifest={"files": [{"path": "counts.csv", "checksum": "abc"}]},
    )
    assert http.get(late).json()["data"]["pre_registered"] is True
    assert http.patch(late, json={"statement": "Falls"}).json()["data"]["pre_registered"] is False
    for path in (late, unchanged):
        assert http.patch(path, json={"confidence": 75}).is_success
    rows = http.get("/claims", params={"project_id": project}).json()["data"]
    assert {row["statement"]: row["pre_registered"] for row in rows} == {
        "Rises sharply": True,
        "Falls": False,
        "Stable": True,
    }


def test_repeating_an_analysis_commit_does_not_duplicate_its_outputs(http, project, analysis):
    datasets = http.get(f"/analyses/{analysis}").json()["data"]["dataset_ids"]
    prior = _post(
        http,
        "/analyses",
        project_id=project,
        dataset_ids=datasets,
        method_hash="earlier",
        code_version="v0",
        status="committed",
    )["analysis_id"]
    path = f"/analyses/{analysis}/commit"
    citation = _artifact("paper")
    figures = [("observed.png", "Observed"), ("predicted.png", "Predicted")]
    body = {
        "claims": [
            {
                "statement": "A single finding",
                "verification_plan": "Repeat with held-out samples",
                "confidence": 60,
                "supported_by_analysis_ids": [prior],
                "external_citations": [citation],
            }
        ],
        "visualizations": [
            {"viz_type": "line", "file_path": file, "caption": caption} for file, caption in figures
        ],
    }
    saved = _post(http, path, **body)
    for replay in (body, {"claims": body["claims"]}, {"visualizations": body["visualizations"]}):
        response = http.post(path, json=replay)
        assert response.status_code == 422, response.text
    assert _post(http, path)["analysis"] == saved["analysis"]
    (claim,) = http.get("/claims", params={"analysis_id": analysis}).json()["data"]
    assert claim["claim_id"] == saved["claims"][0]["claim_id"]
    assert claim["verification_plan"] == "Repeat with held-out samples"
    assert sorted(claim["supported_by_analysis_ids"]) == sorted([analysis, prior])
    (source,) = claim["external_citations"]
    assert {key: source[key] for key in citation} == citation
    rows = http.get("/visualizations", params={"analysis_id": analysis}).json()["data"]
    assert sorted((row["file_path"], row["caption"]) for row in rows) == figures
    assert {row["viz_id"] for row in rows} == {row["viz_id"] for row in saved["visualizations"]}


def test_replaced_output_can_be_promoted_with_its_new_size(http, project, question):
    session = _post(http, "/sessions", project_id=project, session_type="operational")
    path = f"/sessions/{session['session_id']}"
    outputs = f"{path}/outputs"
    _post(http, outputs, file_path="counts.csv", checksum="old", size_bytes=9)
    assert _post(http, outputs, file_path="counts.csv", checksum="old")["size_bytes"] == 9
    _post(http, outputs, file_path="counts.csv", checksum="new")
    promoted = _post(
        http,
        f"{path}/promote-to-dataset",
        primary_question_id=question,
        commit_manifest={"files": [{"path": "counts.csv", "checksum": "new", "size_bytes": 20}]},
    )
    row = http.get(f"/datasets/{promoted['dataset_id']}").json()["data"]
    (file,) = row["commit_manifest"]["files"]
    assert (file["checksum"], file["size_bytes"]) == ("new", 20)


@pytest.mark.parametrize("kind", ["note", "dataset", "citation", "nested citation", "list"])
def test_invalid_metadata_is_rejected_before_saving(http, project, question, kind):
    collision = {"sample": "first", "sample ": "second"}
    if kind == "note":
        path = "/notes"
        body = {"raw_content": "Observation", "metadata": collision}
    elif kind == "dataset":
        path = "/datasets"
        body = {
            "primary_question_id": question,
            "status": "committed",
            "commit_manifest": {
                "files": [{"path": "data.csv", "checksum": "abc"}],
                "metadata": collision,
            },
        }
    else:
        path = "/claims"
        metadata = {
            "citation": collision,
            "nested citation": {"detail": collision},
            "list": ["bad"],
        }
        body = {
            "statement": "Result",
            "confidence": 50,
            "external_citations": [{**_artifact("report"), "metadata": metadata[kind]}],
        }
    response = http.post(path, json={"project_id": project, **body})
    assert response.status_code == 422, response.text
    assert "metadata" in response.text.lower()
    if kind != "list":
        assert "sample" in response.text
    assert http.get(path, params={"project_id": project}).json()["data"] == []


def test_shared_goal_limits_count_only_links_in_the_requested_project(http, project):
    other = _post(http, "/projects", name="Other")["project_id"]
    session = _post(http, "/sessions", project_id=project, session_type="operational")["session_id"]
    question = _post(
        http,
        "/questions",
        project_id=other,
        text="Other question",
        question_type="descriptive",
    )["question_id"]
    targets = [
        ("project", project),
        ("project", other),
        ("question", question),
        ("session", session),
    ]
    goal = _post(
        http,
        "/goals",
        project_id=None,
        goal_type="paper",
        title="Shared",
        links=[
            {"entity_type": kind, "entity_id": key, "relation": "contributes_to"}
            for kind, key in targets
        ],
    )
    for scope, expected in ((project, session), (other, question)):
        graph = http.get(
            f"/projects/{scope}/graph/neighborhood/goal/{goal['goal_id']}",
            params={"max_nodes": 2, "max_edges": 1},
        ).json()["data"]
        assert [item["entity_id"] for item in graph["nodes"]] == [expected]
        assert graph["truncation"]["truncated"] is False


@pytest.fixture
def cited_claims(http, project, analysis):
    expected = {}
    for revision in ("first", "second", "first"):
        citation = _artifact(revision)
        claim = _post(
            http,
            "/claims",
            project_id=project,
            statement=f"Result {len(expected)}",
            confidence=60,
            supported_by_analysis_ids=[analysis],
            external_citations=[citation],
        )
        expected[claim["claim_id"]] = citation["content_hash"]
    return expected


def test_graphs_link_each_claim_to_its_revision_even_across_depths(http, project, cited_claims):
    first, second, third = cited_claims
    for other in (second, third):
        _post(http, f"/claims/{first}/edges", target_claim_id=other, relation="extends")

    base = f"/projects/{project}/graph"
    for path in (base, f"{base}/neighborhood/claim/{first}?depth=2"):
        graph = http.get(path).json()["data"]
        leaves = {
            row["id"]: row["metadata"]["content_hash"]
            for row in graph["nodes"]
            if row["entity_type"] == "external_artifact"
        }
        assert len(leaves) == 2
        assert {
            edge["source"]: leaves[edge["target"]]
            for edge in graph["edges"]
            if edge["relationship"] == "claim_cites"
        } == {f"claim:{key}": value for key, value in cited_claims.items()}


def test_json_ld_keeps_citation_revisions_separate_from_run_and_input(
    http, project, analysis, cited_claims
):
    first = next(iter(cited_claims))
    goal = _post(http, f"/projects/{project}/goals", title="Paper", goal_type="paper")
    layers = http.get(f"/goals/{goal['goal_id']}/ara-artifact").json()["layers"]
    user = http.get("/auth/me").json()["data"]["user_id"]
    export = _post(http, f"/record-exports/users/{user}")["provenance"]
    for document, expected, sources in (
        (export, cited_claims, {"input", "run"}),
        (http.get(f"/analyses/{analysis}/provenance").json(), cited_claims, {"run"}),
        (
            http.get(f"/claims/{first}/provenance").json(),
            {first: cited_claims[first]},
            {"input", "run"},
        ),
        (layers["logic"], cited_claims, set()),
        (layers["trace"], cited_claims, {"run"}),
        (layers["src"], {}, {"run"}),
        (layers["evidence"], {}, {"input"}),
    ):
        nodes = document["@graph"]
        by_id = {node["@id"]: node for node in nodes}
        cited = {}
        used = set()
        for claim in (node for node in nodes if node["@type"] == "lab:Claim"):
            target = by_id[claim["cites"][0]["@id"]]
            assert target["externalUri"] == _artifact("first")["uri"]
            cited[claim["@id"].split("/")[-1]] = target["externalContentHash"]
        assert cited == expected
        for node in nodes:
            if node["@type"] not in ("lab:Analysis", "prov:Activity"):
                continue
            for ref in node.get("used", []):
                target = by_id.get(ref["@id"], {})
                if "externalContentHash" in target:
                    revision = "run" if node["@type"] == "lab:Analysis" else "input"
                    assert target["externalContentHash"] == _artifact(revision)["content_hash"]
                    used.add(revision)
        assert used == sources


def test_write_routes_reject_unknown_and_removed_fields(
    client: TestClient,
    admin_auth_headers: dict[str, str],
):
    headers = admin_auth_headers
    project_id = client.post(
        "/projects",
        json={"name": "Audit project"},
        headers=headers,
    ).json()["data"]["project_id"]

    project_response = client.post(
        "/projects",
        json={"name": "Audit project", "created_by": "spoofed-user"},
        headers=headers,
    )
    assert project_response.status_code == 422

    question_response = client.post(
        "/questions",
        json={
            "project_id": project_id,
            "text": "Should actor identity be derived server side?",
            "question_type": "descriptive",
            "created_by": "spoofed-user",
            "source_provenance": "ocr://note-123",
        },
        headers=headers,
    )
    assert question_response.status_code == 422

    note_response = client.post(
        "/notes",
        json={
            "project_id": project_id,
            "raw_content": "audit test note",
            "created_by": "spoofed-user",
            "extracted_entities": [{"label": "Neuron"}],
        },
        headers=headers,
    )
    assert note_response.status_code == 422

    session_response = client.post(
        "/sessions",
        json={
            "project_id": project_id,
            "session_type": "operational",
            "created_by": "spoofed-user",
            "status": "closed",
        },
        headers=headers,
    )
    assert session_response.status_code == 422
