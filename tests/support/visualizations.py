"""Create the minimum evidence needed to attach a visualization file."""

from fastapi.testclient import TestClient


def create_visualization_context(
    client: TestClient,
    headers: dict[str, str],
) -> dict[str, str]:
    def create(path: str, key: str, **fields: object) -> str:
        response = client.post(path, json=fields, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()["data"][key]

    project = create("/projects", "project_id", name="Visualization asset project")
    question = create(
        "/questions",
        "question_id",
        project_id=project,
        text="Can visualizations carry managed files?",
        question_type="descriptive",
    )
    dataset = create("/datasets", "dataset_id", project_id=project, primary_question_id=question)
    analysis = create(
        "/analyses",
        "analysis_id",
        project_id=project,
        dataset_ids=[dataset],
        method_hash="method-1",
        code_version="v1",
    )
    figure = create(
        "/visualizations",
        "viz_id",
        analysis_id=analysis,
        viz_type="figure",
        file_path="local/path/figure.png",
        caption="Managed figure asset",
    )
    return {"project_id": project, "analysis_id": analysis, "viz_id": figure}
