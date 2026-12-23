"""PostgreSQL analysis searches across datasets and questions."""

from uuid import uuid4

import pytest

from tests.support.project_graph import ProjectRecords

pytestmark = pytest.mark.postgres


def test_postgres_analysis_filters_must_match_the_same_dataset(
    postgres_client, postgres_admin_auth_headers
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Analysis filters")
    first = project.question("Which signal changed?")
    second = project.question("How reproducible is it?")
    sample = project.dataset(first)
    repeat = project.dataset(second)
    control = project.dataset(first)
    run = {
        "kind": "activity",
        "source_system": "s3",
        "uri": "s3://lab-tracker/cross-question/run.json",
        "content_hash": "sha256:cross-question",
        "metadata": {"backend": "postgresql", "dimensions": [2, 3], "verified": True},
    }
    cross = project.analysis("cross-question", [sample, repeat], external_artifacts=[run])
    both = project.analysis("two-matches", [sample, control])
    expected = [cross["analysis_id"], both["analysis_id"]]

    def search(total, **filters):
        return project.page("/analyses", total=total, project_id=project.project_id, **filters)

    for criteria in (
        {"dataset_id": sample},
        {"question_id": first},
        {"dataset_id": sample, "question_id": first},
    ):
        rows = search(2, **criteria)
        assert [row["analysis_id"] for row in rows] == expected, criteria
        assert rows[0]["external_artifacts"] == cross["external_artifacts"]
        assert rows[0]["external_artifacts"][0]["metadata"] == run["metadata"]

    for offset in (0, 1, 2):
        page = search(2, question_id=first, limit=1, offset=offset)
        assert [row["analysis_id"] for row in page] == expected[offset : offset + 1]

    assert search(0, dataset_id=sample, question_id=second) == []
    assert search(0, dataset_id=repeat, question_id=first) == []
    assert search(0, dataset_id=str(uuid4()), question_id=first) == []
