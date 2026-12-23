"""PostgreSQL claim searches and deletion of referenced datasets."""

from uuid import uuid4

import pytest

from tests.support.project_graph import ProjectRecords

pytestmark = pytest.mark.postgres


def test_postgres_claim_filters_select_only_claims_with_the_requested_support(
    postgres_client, postgres_admin_auth_headers
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Claim filters")
    question = project.question("Which treatment helped?")
    sample = project.dataset(question)
    control = project.dataset(question)
    analysis = project.analysis("primary", [sample])["analysis_id"]
    other = project.analysis("control", [control])["analysis_id"]
    citation = {
        "source_system": "doi",
        "uri": "doi:10.1101/postgres-filter",
        "content_hash": "sha256:postgres-filter",
        "metadata": {"backend": "postgresql"},
    }

    def claim(statement, dataset_id, analysis_id, **fields):
        return project.create(
            "/claims",
            statement=statement,
            confidence=0.8,
            supported_by_dataset_ids=[dataset_id],
            supported_by_analysis_ids=[analysis_id],
            **fields,
        )["claim_id"]

    cited = claim("With citation", sample, analysis, external_citations=[citation])
    second = claim("Same support", sample, analysis)
    dataset_only = claim("Same dataset", sample, other)
    analysis_only = claim("Same analysis", control, analysis)

    def claim_ids(total, **filters):
        rows = project.page("/claims", total=total, **filters)
        return [row["claim_id"] for row in rows]

    assert claim_ids(3, dataset_id=sample) == [cited, second, dataset_only]
    assert claim_ids(3, analysis_id=analysis) == [cited, second, analysis_only]
    both = {"dataset_id": sample, "analysis_id": analysis}
    rows = project.page("/claims", total=2, **both)
    assert [row["claim_id"] for row in rows] == [cited, second]
    assert rows[0]["external_citations"][0]["uri"] == citation["uri"]
    for offset in (0, 1, 2):
        assert claim_ids(2, **both, limit=1, offset=offset) == [cited, second][offset : offset + 1]
    assert claim_ids(0, dataset_id=str(uuid4())) == []
    assert claim_ids(0, dataset_id=sample, analysis_id=str(uuid4())) == []
    assert claim_ids(0, dataset_id=str(uuid4()), analysis_id=analysis) == []


def test_postgres_dataset_delete_distinguishes_unreferenced_and_claimed_datasets(
    postgres_client, postgres_admin_auth_headers
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Dataset claim guard")
    question = project.question("Which treatment helped?")
    claimed = project.dataset(question)
    unused = project.dataset(question)
    claim = project.create(
        "/claims",
        statement="This staged dataset remains referenced.",
        confidence=0.5,
        supported_by_dataset_ids=[claimed],
    )

    removed = postgres_client.delete(f"/datasets/{unused}", headers=postgres_admin_auth_headers)
    assert removed.status_code == 200, removed.text
    denied = postgres_client.delete(f"/datasets/{claimed}", headers=postgres_admin_auth_headers)
    assert denied.status_code == 422, denied.text
    assert denied.json()["error"]["code"] == "validation_error"
    assert "claims reference it" in denied.json()["error"]["message"]

    remaining = project.page("/datasets", total=1, project_id=project.project_id)
    assert [row["dataset_id"] for row in remaining] == [claimed]
    linked = project.page("/claims", total=1, dataset_id=claimed)
    assert [row["claim_id"] for row in linked] == [claim["claim_id"]]
