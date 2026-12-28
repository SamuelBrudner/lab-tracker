"""Re-exporting a record must never replace its file with a different record's data."""

import json

import httpx
import pytest

from lab_tracker_client import LTAPIError
from lab_tracker_client.export import export_project_provenance
from tests.support.capture import in_process_tracker
from tests.support.project_graph import two_results


@pytest.mark.parametrize(
    "kind,route",
    [
        ("dataset", "datasets"),
        ("analysis", "analyses"),
        ("claim", "claims"),
        ("question", "questions"),
    ],
)
def test_export_preserves_saved_document_on_stale_reply_and_recovers_on_retry(
    client, admin_auth_headers, tmp_path, kind, route
):
    project, east, west = two_results(client, admin_auth_headers)
    key = f"{kind}_id"
    ara = kind == "question"
    endpoint = "ara-artifact" if ara else "provenance"
    path = f"/{route}/{east[key]}/{endpoint}"
    stale = client.get(f"/{route}/{west[key]}/{endpoint}", headers=admin_auth_headers)
    stale.raise_for_status()
    output = tmp_path / f"{kind}-{east[key]}.{'ara' if ara else 'prov'}.jsonld"
    output.write_bytes(b"previous export")

    def respond(request):
        if request.url.path == path:
            return httpx.Response(200, json=stale.json())
        return client.send(request)

    def export(sdk):
        return export_project_provenance(
            sdk, project_id=project, out_dir=str(tmp_path), include_ara=ara
        )

    with (
        in_process_tracker(
            client, admin_auth_headers, transport=httpx.MockTransport(respond)
        ) as sdk,
        pytest.raises(LTAPIError) as error,
    ):
        export(sdk)
    assert west[key] not in str(error.value)
    assert output.read_bytes() == b"previous export"
    with in_process_tracker(client, admin_auth_headers) as sdk:
        assert str(output) in export(sdk).files
    saved = json.loads(output.read_text())
    if ara:
        assert saved["scope"]["entityId"] == east[key]
        assert set(saved["layers"]) == {"logic", "trace", "src", "evidence"}
    else:
        assert any(node["@id"].endswith(f"/{route}/{east[key]}") for node in saved["@graph"])


@pytest.mark.parametrize("status", [202, 206, 307])
def test_an_unfinished_export_cannot_replace_a_previous_download(
    client, admin_auth_headers, tmp_path, status
):
    project, east, _ = two_results(client, admin_auth_headers)
    dataset = east["dataset_id"]
    output = tmp_path / f"dataset-{dataset}.prov.jsonld"
    output.write_bytes(b"last complete file")

    def respond(request):
        if request.url.path == f"/datasets/{dataset}/provenance":
            partial = {"@graph": [{"@id": f"https://lab.example/datasets/{dataset}"}]}
            return httpx.Response(status, json=partial)
        return client.send(request)

    with (
        in_process_tracker(
            client, admin_auth_headers, transport=httpx.MockTransport(respond)
        ) as sdk,
        pytest.raises(LTAPIError, match=str(status)),
    ):
        export_project_provenance(sdk, project_id=project, out_dir=str(tmp_path))
    assert output.read_bytes() == b"last complete file"


@pytest.mark.parametrize("status", [202, 206, 307])
def test_unfinished_list_does_not_claim_a_successful_empty_export(
    client, admin_auth_headers, tmp_path, status
):
    project, _, _ = two_results(client, admin_auth_headers)

    def respond(request):
        return httpx.Response(status, json={"data": [], "meta": {"total": 0}})

    with (
        in_process_tracker(
            client, admin_auth_headers, transport=httpx.MockTransport(respond)
        ) as sdk,
        pytest.raises(LTAPIError, match=str(status)),
    ):
        export_project_provenance(sdk, project_id=project, out_dir=str(tmp_path / "export"))
    assert not list((tmp_path / "export").iterdir())
