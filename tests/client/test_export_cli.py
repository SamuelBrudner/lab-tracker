"""The client export writes provenance sidecars that survive without a server."""

from __future__ import annotations

import argparse
import json

import httpx
import pytest

from lab_tracker_client import LabTracker
from lab_tracker_client import cli as lt_cli


def _json_response(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _list_payload(items: list[dict]) -> dict:
    return {"data": items, "meta": {"limit": 200, "offset": 0, "total": len(items)}}


def _prov_doc(entity_id: str) -> dict:
    return {"@context": {"prov": "http://www.w3.org/ns/prov#"}, "@id": entity_id}


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/datasets":
        return _json_response(
            _list_payload(
                [
                    {
                        "dataset_id": "ds-1",
                        "commit_manifest": {
                            "files": [
                                {"path": "raw/session001.nwb"},
                                {"path": "raw/session002.nwb"},
                            ]
                        },
                    }
                ]
            )
        )
    if path == "/analyses":
        return _json_response(_list_payload([{"analysis_id": "an-1"}]))
    if path == "/claims":
        return _json_response(_list_payload([{"claim_id": "cl-1"}]))
    if path.endswith("/provenance"):
        entity_id = path.split("/")[2]
        return _json_response(_prov_doc(entity_id))
    return httpx.Response(500, json={"error": {"message": f"unexpected {path}"}})


def _args(**overrides: object) -> argparse.Namespace:
    values = {
        "project": "project-1",
        "out": "",
        "since": None,
        "until": None,
        "data_root": None,
        "ara": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.fixture
def dataset_files(tmp_path, tracker, api):
    def create_dataset(name, paths):
        for name_on_disk in paths:
            path = tmp_path / "data" / name_on_disk
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name_on_disk)
        project = tracker.get_or_create_project(name=name).id
        question = tracker.get_or_create_question(
            project_id=project, text="Ready?", status="active"
        )
        dataset = api(
            "POST",
            "/datasets",
            project_id=project,
            primary_question_id=question.id,
            status="committed",
            commit_manifest={"files": [{"path": path, "checksum": "abc"} for path in paths]},
        )
        return project, dataset["dataset_id"]

    return create_dataset


def test_export_writes_only_the_selected_projects_sidecars(
    tmp_path, client, admin_auth_headers, dataset_files, capsys
):
    data_root = tmp_path / "data"
    out_dir = tmp_path / "export"
    project, dataset = dataset_files(
        "Selected", ["raw/session001.nwb", "raw/session002.nwb", "processed/scores.csv"]
    )
    dataset_files("Other", ["other/private.nwb"])
    lt_cli.main(
        ["export", "--project", project, "--out", str(out_dir), "--data-root", str(data_root)]
    )
    summary = json.loads(capsys.readouterr().out)
    sidecars = [
        folder / f"dataset-{dataset}.prov.jsonld"
        for folder in (out_dir, data_root / "raw", data_root / "processed")
    ]
    assert sorted(summary["files"]) == sorted(map(str, sidecars))
    assert set(tmp_path.rglob("*.jsonld")) == set(sidecars)
    served = client.get(f"/datasets/{dataset}/provenance", headers=admin_auth_headers)
    assert served.status_code == 200
    for path in sidecars:
        assert json.loads(path.read_text(encoding="utf-8")) == served.json()


@pytest.mark.parametrize("link_back", [False, True])
def test_export_keeps_sidecars_under_the_selected_data_root(
    tmp_path, dataset_files, capsys, link_back
):
    root = tmp_path / "data"
    output = tmp_path / "export"
    archive = tmp_path / "other-project"
    archive.mkdir()
    root.mkdir()
    try:
        (root / "history").symlink_to(archive, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory links unavailable: {exc}")
    project, dataset = dataset_files("Local", ["history/recording.nwb", "raw/local.nwb"])
    filename = f"dataset-{dataset}.prov.jsonld"
    if link_back:
        (archive / filename).symlink_to(root / "raw" / "local.nwb")
    lt_cli.main(["export", "--project", project, "--out", str(output), "--data-root", str(root)])
    summary = json.loads(capsys.readouterr().out)
    if link_back:
        assert (archive / filename).read_text() == "raw/local.nwb"
    else:
        assert not (archive / filename).exists()
    assert (root / "raw" / filename).read_bytes() == (output / filename).read_bytes()
    assert set(summary["files"]) == {str(root / "raw" / filename), str(output / filename)}


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_export_never_writes_through_a_sidecar_link_to_raw_data(
    tmp_path, dataset_files, capsys, link
):
    root = tmp_path / "data"
    output = tmp_path / "export"
    output.mkdir()
    project, dataset = dataset_files("Recordings", ["raw/session.nwb"])
    recording = root / "raw" / "session.nwb"
    original = recording.read_bytes()
    name = f"dataset-{dataset}.prov.jsonld"
    sidecars = [output / name, recording.parent / name]
    for path in sidecars:
        try:
            if link == "symlink":
                path.symlink_to(recording)
            else:
                path.hardlink_to(recording)
        except OSError as exc:
            pytest.skip(f"{link} unavailable: {exc}")

    lt_cli.main(["export", "--project", project, "--out", str(output), "--data-root", str(root)])

    assert recording.read_bytes() == original
    assert set(json.loads(capsys.readouterr().out)["files"]) == set(map(str, sidecars))
    assert json.loads(sidecars[0].read_bytes()) == json.loads(sidecars[1].read_bytes())


def _graph_prov_doc(base: str, route: str, entity_id: str) -> dict:
    return {
        "@context": {"prov": "http://www.w3.org/ns/prov#"},
        "@graph": [{"@id": f"{base}/{route}/{entity_id}", "@type": "prov:Entity"}],
    }


def _graph_handler(identifier_base: str):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/datasets":
            return _json_response(_list_payload([{"dataset_id": "ds-1"}]))
        if path in ("/analyses", "/claims"):
            return _json_response(_list_payload([]))
        if path.endswith("/provenance"):
            route, entity_id = path.split("/")[1:3]
            return _json_response(_graph_prov_doc(identifier_base, route, entity_id))
        return httpx.Response(500, json={"error": {"message": f"unexpected {path}"}})

    return handler


def test_export_notes_host_relative_identifiers(tmp_path) -> None:
    from lab_tracker_client.export import export_project_provenance

    handler = _graph_handler("http://testserver")
    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(handler)) as lt:
        result = export_project_provenance(lt, project_id="p1", out_dir=str(tmp_path))

    assert result.identifier_root == "http://testserver"
    assert result.identifier_note is not None
    assert "LAB_TRACKER_BASE_URL" in result.identifier_note
    assert result.to_dict()["identifier_note"] == result.identifier_note


def test_export_stays_quiet_for_canonical_identifiers(tmp_path) -> None:
    from lab_tracker_client.export import export_project_provenance

    handler = _graph_handler("https://lab.example.org")
    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(handler)) as lt:
        result = export_project_provenance(lt, project_id="p1", out_dir=str(tmp_path))

    assert result.identifier_root == "https://lab.example.org"
    assert result.identifier_note is None
    assert "identifier_note" not in result.to_dict()


def _ara_doc(scope: str, entity_id: str) -> dict:
    return {
        "@context": {"prov": "http://www.w3.org/ns/prov#"},
        "@id": f"http://testserver/{scope}/{entity_id}/ara-artifact",
        "@type": "lab:AraArtifact",
        "layers": {},
    }


def _ara_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/projects/project-1/goals":
        return _json_response(_list_payload([{"goal_id": "g1", "title": "Paper"}]))
    if path == "/questions":
        return _json_response(
            _list_payload(
                [
                    {"question_id": "q1", "text": "Root", "parent_question_ids": []},
                    {"question_id": "q2", "text": "Child", "parent_question_ids": ["q1"]},
                ]
            )
        )
    if path.endswith("/ara-artifact"):
        scope, entity_id = path.split("/")[1:3]
        return _json_response(_ara_doc(scope, entity_id))
    return _handler(request)


def test_export_ara_writes_goal_and_root_question_artifacts(tmp_path) -> None:
    out_dir = tmp_path / "export"
    with LabTracker(
        base_url="http://testserver", transport=httpx.MockTransport(_ara_handler)
    ) as lt:
        summary = lt_cli._cmd_export(lt, _args(out=str(out_dir), ara=True))

    assert summary["counts"] == {
        "dataset": 1,
        "analysis": 1,
        "claim": 1,
        "ara_goal": 1,
        "ara_question": 1,
    }
    goal_artifact = out_dir / "goal-g1.ara.jsonld"
    question_artifact = out_dir / "question-q1.ara.jsonld"
    assert goal_artifact.is_file()
    assert question_artifact.is_file()
    assert json.loads(goal_artifact.read_text(encoding="utf-8"))["@type"] == "lab:AraArtifact"
    assert json.loads(question_artifact.read_text(encoding="utf-8"))["@id"].endswith(
        "/questions/q1/ara-artifact"
    )
    # The child question's story lives inside its root's subtree: no file of its own.
    assert not (out_dir / "question-q2.ara.jsonld").exists()
    assert str(goal_artifact) in summary["files"]
    assert str(question_artifact) in summary["files"]


def test_export_without_ara_flag_never_calls_ara_routes(tmp_path) -> None:
    def strict_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/ara-artifact") or path in ("/questions", "/projects/project-1/goals"):
            return httpx.Response(500, json={"error": {"message": f"unexpected {path}"}})
        return _handler(request)

    with LabTracker(
        base_url="http://testserver", transport=httpx.MockTransport(strict_handler)
    ) as lt:
        summary = lt_cli._cmd_export(lt, _args(out=str(tmp_path / "export")))

    assert summary["counts"] == {"dataset": 1, "analysis": 1, "claim": 1}
    assert not list((tmp_path / "export").glob("*.ara.jsonld"))


def test_goal_export_matches_the_served_artifact(client, admin_auth_headers, tmp_path):
    project = client.post("/projects", json={"name": "Archive"}, headers=admin_auth_headers).json()[
        "data"
    ]["project_id"]
    goal = client.post(
        f"/projects/{project}/goals",
        json={"goal_type": "paper", "title": "Paper"},
        headers=admin_auth_headers,
    ).json()["data"]["goal_id"]
    served = client.get(f"/goals/{goal}/ara-artifact", headers=admin_auth_headers)
    assert served.status_code == 200

    with LabTracker(
        base_url="http://testserver",
        access_token=admin_auth_headers["Authorization"].split()[1],
        transport=client._transport,
    ) as lt:
        lt_cli._cmd_export(lt, _args(project=project, out=str(tmp_path), ara=True))

    artifact = json.loads((tmp_path / f"goal-{goal}.ara.jsonld").read_text())
    assert artifact["@id"] == served.json()["@id"]
    assert artifact["layers"].keys() == served.json()["layers"].keys()


def test_complete_export_includes_records_beyond_the_first_page(tmp_path):
    kinds = {
        "/datasets": "dataset",
        "/analyses": "analysis",
        "/claims": "claim",
        "/projects/project-1/goals": "goal",
        "/questions": "question",
    }

    def respond(request):
        path = request.url.path
        if path in kinds:
            kind = kinds[path]
            offset = int(request.url.params.get("offset", 0))
            limit = int(request.url.params.get("limit", 200))
            items = [{f"{kind}_id": f"{kind}{i}"} for i in range(offset, min(offset + limit, 201))]
            return _json_response(
                {"data": items, "meta": {"total": 201, "limit": limit, "offset": offset}}
            )
        return _json_response(_prov_doc(path.split("/")[2]))

    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(respond)) as lt:
        summary = lt_cli._cmd_export(lt, _args(out=str(tmp_path), ara=True))
    expected = {f"{kind}{i}" for kind in kinds.values() for i in range(201)}
    assert {json.loads(p.read_text())["@id"] for p in tmp_path.glob("*.jsonld")} == expected
    assert len(summary["files"]) == len(expected)


def test_ara_artifact_rejects_unknown_scope() -> None:
    from lab_tracker_client import LTValidationError

    with (
        LabTracker(base_url="http://testserver", transport=httpx.MockTransport(_handler)) as lt,
        pytest.raises(LTValidationError, match="scope must be one of"),
    ):
        lt.ara_artifact("datasets", "ds-1")


def test_cli_export_keeps_committed_datasets_windowed_analyses_and_supported_claims(
    tracker, api, capsys, tmp_path
):
    project = tracker.get_or_create_project(name="Archive").id
    question = tracker.get_or_create_question(project_id=project, text="Ready?", status="active")
    dataset = api(
        "POST",
        "/datasets",
        project_id=project,
        primary_question_id=question.id,
        status="committed",
        commit_manifest={"files": [{"path": "table.csv", "checksum": "abc"}]},
    )["dataset_id"]

    api("POST", "/datasets", project_id=project, primary_question_id=question.id, status="staged")
    claim = api(
        "POST",
        "/claims",
        project_id=project,
        statement="Ready for release",
        confidence=80,
        status="supported",
        answers_question_ids=[question.id],
        supported_by_dataset_ids=[dataset],
    )["claim_id"]
    api(
        "POST",
        "/claims",
        project_id=project,
        statement="Still under review",
        confidence=50,
        status="proposed",
    )

    def analysis(method, status="committed"):
        return api(
            "POST",
            "/analyses",
            project_id=project,
            dataset_ids=[dataset],
            method_hash=method,
            code_version="v1",
            status=status,
        )

    before = analysis("before")
    start = analysis("start")
    analysis("draft", status="staged")
    end = analysis("end")

    def check_export(folder, expected, *options):
        out = tmp_path / folder
        lt_cli.main(["export", "--project", project, "--out", str(out), *options])
        summary = json.loads(capsys.readouterr().out)
        assert summary["counts"] == {"dataset": 1, "analysis": len(expected), "claim": 1}
        expected_files = {
            f"dataset-{dataset}.prov.jsonld": dataset,
            f"claim-{claim}.prov.jsonld": claim,
        }
        for record in expected:
            aid = record["analysis_id"]
            expected_files[f"analysis-{aid}.prov.jsonld"] = aid
        assert {path.name for path in out.iterdir()} == set(expected_files)
        for name, record_id in expected_files.items():
            graph = json.loads((out / name).read_text())["@graph"]
            assert record_id in {node["@id"].split("/")[-1] for node in graph}

    check_export("all", [before, start, end])
    check_export(
        "window", [start], "--since", start["committed_at"], "--until", end["committed_at"]
    )


def test_narrow_export_includes_goal_memo_and_source_session_with_its_notes(tracker, api):
    pid = tracker.get_or_create_project(name="Scope").id
    qid = tracker.get_or_create_question(project_id=pid, text="Primary?", status="active").id
    sid = api("POST", "/sessions", project_id=pid, session_type="operational")["session_id"]
    api("POST", f"/sessions/{sid}/outputs", file_path="data.csv", checksum="abc")
    dataset = api("POST", f"/sessions/{sid}/promote-to-dataset", primary_question_id=qid)
    session_note = tracker.upsert_note(
        project_id=pid, content="Session memo", targets=[("session", sid)]
    )
    goals = [
        api("POST", f"/projects/{pid}/goals", title=title, goal_type="paper")["goal_id"]
        for title in ["Paper", "Another"]
    ]
    memos = [
        tracker.upsert_note(project_id=pid, content=f"Memo {g}", targets=[("goal", g)]).id
        for g in goals
    ]
    api(
        "POST",
        f"/goals/{goals[0]}/links",
        entity_type="dataset",
        entity_id=dataset["dataset_id"],
        relation="supporting_evidence",
        link_status="committed",
    )
    for kind, key in [("goals", goals[0]), ("questions", qid)]:
        graph = tracker.ara_artifact(kind, key, layer="evidence")["@graph"]
        nodes = {node["@id"]: node for node in graph}
        origin = next(node["sourceSession"]["@id"] for node in graph if "sourceSession" in node)
        assert nodes[origin]["sessionType"] == "operational"
        assert origin.endswith(sid)
        ids = {iri.split("/")[-1] for iri in nodes}
        assert session_note.id in ids
        assert memos[1] not in ids
        assert (memos[0] in ids) == (kind == "goals")


@pytest.mark.parametrize("scope", ["goal", "question"])
def test_ara_only_export_names_the_host_and_includes_just_the_linked_session(
    tracker, api, capsys, tmp_path, scope
):
    pid = tracker.get_or_create_project(name="Archive").id
    pairs = []
    for name in ("Linked", "Other"):
        session = api("POST", "/sessions", project_id=pid, session_type="operational")["session_id"]
        note = tracker.upsert_note(project_id=pid, content=name, targets=[("session", session)])
        pairs.append((session, note.id))
    if scope == "goal":
        root = api("POST", f"/projects/{pid}/goals", title="Paper", goal_type="paper")["goal_id"]
        api(
            "POST",
            f"/goals/{root}/links",
            entity_type="session",
            entity_id=pairs[0][0],
            relation="supporting_evidence",
            link_status="committed",
        )
    else:
        root = tracker.get_or_create_question(project_id=pid, text="Why?", status="active").id
        child = tracker.get_or_create_question(
            project_id=pid, text="How?", status="active", parent_question_ids=[root]
        )
        api("POST", f"/sessions/{pairs[0][0]}/promote", primary_question_id=child.id)
    lt_cli.main(["export", "--project", pid, "--ara", "--out", str(tmp_path)])
    output = capsys.readouterr()
    assert json.loads(output.out)["identifier_root"] == "http://testserver"
    assert "LAB_TRACKER_BASE_URL" in output.err
    artifact = json.loads((tmp_path / f"{scope}-{root}.ara.jsonld").read_text())
    ids = {node["@id"].split("/")[-1] for node in artifact["layers"]["evidence"]["@graph"]}
    assert set(pairs[0]) <= ids
    assert ids.isdisjoint(pairs[1])
