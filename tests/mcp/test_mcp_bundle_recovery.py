"""Check saved records and downloads after a bundle is retried or refused."""

import hashlib
from contextlib import closing

import httpx
import pytest

from lab_tracker.mcp_api_client import LabTrackerAPIClient, LabTrackerAPIError, MCPSettings
from lab_tracker.mcp_evidence_bundle import record_evidence_bundle
from tests.support.mcp import call_tool
from tests.support.project_graph import ProjectRecords
from tests.support.visualizations import create_visualization_context

pytestmark = pytest.mark.feature_reads

BUNDLE = "lab_tracker_record_evidence_bundle"


@pytest.mark.parametrize("existing", [False, True], ids=["new-figure", "replace-figure"])
def test_bundle_retry_keeps_a_later_figure_edit(
    tmp_path, client, admin_auth_headers, ask, existing
):
    context = create_visualization_context(client, admin_auth_headers)
    original = tmp_path / "plot.png"
    original.write_bytes(b"first version")
    revision = tmp_path / "revision.png"
    revision.write_bytes(b"reviewer's edit")

    def attach(viz_id, path):
        return ask("lab_tracker_upload_visualization_file", viz_id=viz_id, file_path=str(path))[
            "data"
        ]["asset"]

    def download(viz_id):
        result = client.get(f"/visualizations/{viz_id}/file/download", headers=admin_auth_headers)
        assert result.status_code == 200, result.text
        return result.content

    if existing:
        attach(context["viz_id"], revision)
        figure = {"visualization_id": context["viz_id"]}
    else:
        figure = {
            "viz_type": "plot",
            "file_path": "plot.png",
            "analysis_id": context["analysis_id"],
        }
    args = dict(
        project_id=context["project_id"],
        visualization={**figure, "upload_file": True, "upload_file_path": str(original)},
        source_note={"raw_content": "For review"},
        idempotency_key="figure-1",
    )
    assert ask(BUNDLE, **args)["data"]["outcome"] == "preview"
    if existing:
        assert download(context["viz_id"]) == revision.read_bytes()
    first = ask(BUNDLE, dry_run=False, **args)["data"]
    viz_id = first["component_ids"]["visualization_id"]
    if existing:
        assert viz_id == context["viz_id"]
    assert download(viz_id) == original.read_bytes()
    retry = ask(BUNDLE, dry_run=False, **args)["data"]
    assert retry["attachment"]["outcome"] == "reused"
    assert retry["attachment"]["storage_id"] == first["attachment"]["storage_id"]

    edited = attach(viz_id, revision)
    stale = call_tool(client, admin_auth_headers, BUNDLE, dry_run=False, **args)
    assert download(viz_id) == revision.read_bytes()
    current = client.get(f"/visualizations/{viz_id}", headers=admin_auth_headers).json()["data"]
    assert current["asset"]["storage_id"] == edited["storage_id"]
    assert stale["error"]["status_code"] == 409
    assert "committed" in stale["error"]["message"]
    notes = ask("lab_tracker_list_notes", project_id=context["project_id"])["data"]
    assert [row["note_id"] for row in notes] == [first["component_ids"]["source_note_id"]]


@pytest.mark.parametrize(
    "invalid",
    [
        {"kind": "existing", "raw_content": "Would become a new note"},
        {"source_note_id": " ", "raw_content": "Missing identifier"},
    ],
)
def test_broken_reference_never_creates_a_new_note(client, admin_auth_headers, ask, invalid):
    records = ProjectRecords(client, admin_auth_headers, "Import notes")
    args = dict(project_id=records.project_id, dry_run=False, idempotency_key="note-ref")
    result = call_tool(client, admin_auth_headers, BUNDLE, source_note=invalid, **args)
    assert records.page("/notes", project_id=records.project_id, total=0) == []
    assert result["error"]["code"] == "validation_error"
    assert (
        ask(BUNDLE, source_note={"raw_content": "Corrected"}, **args)["data"]["outcome"]
        == "created"
    )


def test_conflicting_note_ids_never_bind_the_wrong_record(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Import notes")
    first, second = [
        records.create("/notes", raw_content=text)["note_id"] for text in ("First", "Second")
    ]
    args = dict(project_id=records.project_id, dry_run=False, idempotency_key="two-ids")
    result = call_tool(
        client,
        admin_auth_headers,
        BUNDLE,
        **args,
        source_note={"source_note_id": second, "note_id": first},
    )
    assert result["error"]["code"] == "validation_error"
    corrected = ask(BUNDLE, **args, source_note={"source_note_id": second, "note_id": second})
    assert corrected["data"]["component_ids"]["source_note_id"] == second


@pytest.mark.parametrize("upload_options", [{"upload_file": "true"}, {}, {"upload_file": 1}])
def test_incomplete_upload_request_does_not_commit_without_the_file(
    client, admin_auth_headers, ask, tmp_path, upload_options
):
    context = create_visualization_context(client, admin_auth_headers)
    image = tmp_path / "plot.png"
    image.write_bytes(b"source content")
    figure = {"viz_id": context["viz_id"], "upload_file_path": str(image)}
    args = dict(
        project_id=context["project_id"],
        source_note={"raw_content": "Expected attachment"},
        dry_run=False,
        idempotency_key="require-attachment",
    )
    result = call_tool(
        client, admin_auth_headers, BUNDLE, **args, visualization={**figure, **upload_options}
    )
    assert ask("lab_tracker_list_notes", project_id=context["project_id"])["data"] == []
    assert "upload_file" in result["error"]["message"]
    saved = ask(BUNDLE, **args, visualization={**figure, "upload_file": True})
    assert saved["data"]["attachment"]["outcome"] == "created"


def test_new_figure_on_an_older_server_keeps_the_file_attached_before_upload(
    client, admin_auth_headers, ask, tmp_path
):
    context = create_visualization_context(client, admin_auth_headers)
    image = tmp_path / "plot.png"
    image.write_bytes(b"original")
    revision = tmp_path / "review.png"
    revision.write_bytes(b"reviewed")
    figures = []

    def older_server(request):
        response = client.send(request)
        if request.url.path != "/evidence-bundles":
            return response
        body = response.json()
        data = body["data"]
        for step in data["plan"]:
            step.pop("details", None)
        viz_id = data["component_ids"]["visualization_id"]
        figures.append(viz_id)
        ask("lab_tracker_upload_visualization_file", viz_id=viz_id, file_path=str(revision))
        return httpx.Response(response.status_code, json=body)

    settings = MCPSettings(
        base_url="http://testserver", api_key=admin_auth_headers["Authorization"].split()[1]
    )
    transport = httpx.MockTransport(older_server)
    with (
        closing(LabTrackerAPIClient(settings, transport=transport)) as api,
        pytest.raises(LabTrackerAPIError) as conflict,
    ):
        record_evidence_bundle(
            api,
            project_id=context["project_id"],
            dry_run=False,
            idempotency_key="competing-upload",
            visualization={
                "analysis_id": context["analysis_id"],
                "viz_type": "plot",
                "file_path": image.name,
                "upload_file": True,
                "upload_file_path": str(image),
            },
        )
    assert conflict.value.status_code == 409
    saved = client.get(f"/visualizations/{figures[0]}/file/download", headers=admin_auth_headers)
    assert saved.content == revision.read_bytes()


def test_interrupted_replacement_can_finish_if_the_earlier_file_is_still_current(
    client, admin_auth_headers, ask, tmp_path
):
    context = create_visualization_context(client, admin_auth_headers)
    viz_id = context["viz_id"]
    image = tmp_path / "plot.png"
    image.write_bytes(b"old version")
    ask("lab_tracker_upload_visualization_file", viz_id=viz_id, file_path=str(image))
    image.write_bytes(b"revised version")
    args = dict(project_id=context["project_id"], dry_run=False, idempotency_key="resume")
    # The server saved the graph. The uploader stopped before sending any bytes.
    receipt = client.post(
        "/evidence-bundles",
        headers=admin_auth_headers,
        json={
            **args,
            "visualization": {
                "kind": "existing",
                "viz_id": viz_id,
                "upload_intent": {
                    "checksum_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                    "size_bytes": image.stat().st_size,
                    "filename": image.name,
                    "content_type": "image/png",
                },
            },
        },
    )
    assert receipt.status_code == 201, receipt.text
    retry = ask(
        BUNDLE,
        **args,
        visualization={
            "viz_id": viz_id,
            "upload_file": True,
            "upload_file_path": str(image),
        },
    )
    assert retry["data"]["outcome"] == "reused"
    assert (
        client.get(f"/visualizations/{viz_id}/file/download", headers=admin_auth_headers).content
        == image.read_bytes()
    )


def test_registered_bundle_preview_commit_replay_and_conflict(client, admin_auth_headers, ask):
    records = ProjectRecords(client, admin_auth_headers, "Shared findings")
    arguments = dict(
        project_id=records.project_id,
        primary_question_id=records.question("What changed?"),
        dataset={},
        analysis={"method_hash": "method-v1", "code_version": "v1"},
        claim={"statement": "Combined estimate", "confidence": 60},
        source_note={"raw_content": "One source"},
        idempotency_key="import-1",
        origin="ai_executed",
    )
    tool = "lab_tracker_record_evidence_bundle"
    assert ask(tool, **arguments)["data"]["outcome"] == "preview"
    for path in ("notes", "datasets", "analyses", "claims"):
        assert records.page("/" + path, total=0, project_id=records.project_id) == []
    first = ask(tool, **arguments, dry_run=False)["data"]
    retry = ask(tool, **arguments, dry_run=False)["data"]
    assert first["outcome"] == "created"
    assert retry["outcome"] == "reused"
    assert first["component_ids"] == retry["component_ids"]
    changed = dict(arguments, source_note={"raw_content": "Conflicting source"})
    conflict = call_tool(client, admin_auth_headers, tool, **changed, dry_run=False)
    assert conflict["error"]["status_code"] == 409
    for path, key in [
        ("notes", "note_id"),
        ("datasets", "dataset_id"),
        ("analyses", "analysis_id"),
        ("claims", "claim_id"),
    ]:
        (saved,) = records.page("/" + path, total=1, project_id=records.project_id)
        assert saved[key] == first["component_ids"]["source_note_id" if path == "notes" else key]
        assert saved["origin"] == "ai_executed"
        if path == "notes":
            assert saved["raw_content"] == "One source"
