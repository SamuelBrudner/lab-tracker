"""Check completed client work through the CLI, persisted records and exported files."""

from __future__ import annotations

import json
from contextlib import closing

import httpx
import pytest

from lab_tracker.mcp_api_client import LabTrackerAPIClient, MCPSettings
from lab_tracker_client import LabTracker, LTConflictError, LTValidationError, cli
from tests.support.capture import cli_tracker
from tests.support.project_graph import two_results


@pytest.fixture
def api(client, admin_auth_headers):
    def request(method, path, **fields):
        response = client.request(
            method, path, headers=admin_auth_headers, json=fields if fields else None
        )
        response.raise_for_status()
        return response.json()["data"]

    return request


@pytest.fixture
def tracker(client, admin_auth_headers, monkeypatch):
    with cli_tracker(client, admin_auth_headers, monkeypatch) as sdk:
        yield sdk


def test_question_filters_distinguish_children_from_all_descendants(tracker):
    project = tracker.get_or_create_project(name="Tree").id

    def question(text, parent=None):
        return tracker.get_or_create_question(
            project_id=project, text=text, parent_question_ids=[parent] if parent else []
        ).id

    root = question("What?")
    child = question("Where?", root)
    grandchild = question("How?", child)
    children = tracker.list_questions(project_id=project, parent_question_id=root)
    descendants = tracker.list_questions(project_id=project, ancestor_question_id=root)
    assert [q.id for q in children] == [child]
    assert sorted(q.id for q in descendants) == sorted([child, grandchild])


def test_notes_filter_by_the_specific_question(tracker):
    project = tracker.get_or_create_project(name="Linked notes").id
    notes = {}
    for title in ("East", "West"):
        question = tracker.get_or_create_question(project_id=project, text=title).id
        notes[question] = tracker.upsert_note(
            project_id=project, content=title, targets=[("question", question)]
        ).id
    for target, note_id in notes.items():
        rows = tracker.list_notes(
            project_id=project, target_entity_type="question", target_entity_id=target
        )
        assert [note.id for note in rows] == [note_id]


def test_sessions_filter_by_type_within_one_project(api, tracker):
    project = tracker.get_or_create_project(name="Mixed sessions").id
    question = tracker.get_or_create_question(project_id=project, text="Why?", status="active")
    operational = api("POST", "/sessions", project_id=project, session_type="operational")
    scientific = api(
        "POST",
        "/sessions",
        project_id=project,
        session_type="scientific",
        primary_question_id=question.id,
    )
    for saved in (operational, scientific):
        rows = tracker.list_sessions(project_id=project, session_type=saved["session_type"])
        assert [session.id for session in rows] == [saved["session_id"]]


def test_filtering_evidence_follows_only_the_selected_links(client, admin_auth_headers, tracker):
    project, east, west = two_results(client, admin_auth_headers)
    for lookup, result, first, second in (
        (tracker.list_analyses, "analysis_id", "dataset_id", "question_id"),
        (tracker.list_claims, "claim_id", "analysis_id", "dataset_id"),
        (tracker.list_visualizations, "viz_id", "analysis_id", "claim_id"),
    ):
        for key in (first, second):
            rows = lookup(project_id=project, **{key: west[key]})
            assert [row[result] for row in rows] == [west[result]]
        assert not lookup(project_id=project, **{first: east[first], second: west[second]})


def test_question_update_saves_all_requested_changes_together(tracker, api):
    pid = tracker.get_or_create_project(name="Methods").id
    parent = tracker.get_or_create_question(project_id=pid, text="Parent?")
    child = tracker.get_or_create_question(project_id=pid, text="Child?")
    changes = {
        "question_type": "descriptive",
        "hypothesis": "Updated hypothesis",
        "parent_question_ids": [parent.id],
    }
    result = tracker.get_or_create_question(
        project_id=pid, text="Child?", on_conflict="update", **changes
    )
    assert result.id == child.id
    stored = api("GET", f"/questions/{child.id}")
    assert {key: stored[key] for key in changes} == changes
    tracker.get_or_create_question(
        project_id=pid,
        text="Child?",
        parent_question_ids=[],
        hypothesis=None,
        on_conflict="update",
    )
    stored = api("GET", f"/questions/{child.id}")
    assert stored["parent_question_ids"] == []
    assert stored["hypothesis"] is None
    assert stored["question_type"] == "descriptive"


def test_repeated_project_description_reuses_saved_text(tracker, api):
    options = {"name": "Writing", "description": "  Report figures  "}
    original = tracker.get_or_create_project(**options)
    repeated = tracker.get_or_create_project(**options)
    assert repeated.id == original.id
    assert repeated.action == "reused"
    assert api("GET", f"/projects/{original.id}")["description"] == "Report figures"


@pytest.mark.parametrize("kind", ["project", "question"])
def test_ambiguous_edits_leave_both_records_intact(tracker, api, kind):
    if kind == "project":
        save = tracker.get_or_create_project
        fields, changes = {"name": "Shared name"}, {"description": "Updated"}
    else:
        save = tracker.get_or_create_question
        project = tracker.get_or_create_project(name="Questions")
        fields = {"text": "Which?", "question_type": "other", "project_id": project.id}
        changes = {"hypothesis": "Updated"}
    route = f"/{kind}s"
    for _ in range(2):
        api("POST", route, **fields)
    before = api("GET", route)
    with pytest.raises(LTValidationError, match="Multiple"):
        save(**fields, **changes, on_conflict="update")
    assert api("GET", route) == before


def test_ambiguous_note_commit_leaves_both_batches_staged(tracker, api, capsys):
    pid = tracker.get_or_create_project(name="Review").id
    for batch in ["A", "B"]:
        api("POST", "/notes", project_id=pid, raw_content="Run finished", metadata={"batch": batch})
    with pytest.raises(SystemExit) as failure:
        cli.main(["note", "--project", pid, "--text", "Run finished", "--status", "committed"])
    assert failure.value.code != 0
    assert "multiple notes" in capsys.readouterr().err.lower()
    notes = api("GET", f"/notes?project_id={pid}")
    assert {n["metadata"]["batch"]: n["status"] for n in notes} == {"A": "staged", "B": "staged"}


@pytest.mark.parametrize(
    "value", ["{", "[]", '{"k":[]}', '{"k":null}', '{"k":1,"k":2}', '{" k":1,"k":2}', '{"k":NaN}']
)
def test_note_rejects_bad_metadata_without_saving(tracker, api, capsys, value):
    pid = tracker.get_or_create_project(name="Intake").id
    with pytest.raises(SystemExit) as failure:
        cli.main(["note", "--project", pid, "--text", "Reading", "--metadata", value])
    assert failure.value.code != 0
    error = capsys.readouterr().err
    assert "--metadata" in error and "Traceback" not in error
    assert api("GET", "/notes") == []


def test_failed_binding_leaves_local_file_and_server_unchanged(tracker, api, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    binding = tmp_path / "lt_ids.json"
    binding.write_text("{unfinished")
    with pytest.raises(SystemExit) as failure:
        cli.main(["project", "bind", "--name", "New", "--create", "--yes"])
    assert failure.value.code != 0
    assert binding.read_text() == "{unfinished"
    assert api("GET", "/projects") == []


def test_offline_binding_only_keeps_a_verified_name_for_the_same_id(
    tracker, monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    first, other = [tracker.get_or_create_project(name=name).id for name in ["First", "Other"]]

    def bind(pid):
        cli.main(["project", "bind", "--project-id", pid, "--yes"])
        result = json.loads(capsys.readouterr().out)
        saved = json.loads((tmp_path / "lt_ids.json").read_text())
        assert saved["project_id"] == result["project_id"] == pid
        assert saved.get("project_name", "") == result["project_name"]
        return saved.get("project_name")

    assert bind(first) == "First"

    def offline(request):
        raise httpx.ConnectError("Offline", request=request)

    monkeypatch.setattr(
        LabTracker,
        "from_env",
        lambda: LabTracker(base_url="http://testserver", transport=httpx.MockTransport(offline)),
    )
    assert bind(first) == "First"
    assert not bind(other)


@pytest.mark.parametrize("cache", [False, True])
def test_shared_index_never_deduplicates_across_destinations(tracker, api, tmp_path, cache):
    first, other = [tracker.get_or_create_project(name=name).id for name in ["First", "Other"]]
    path = tmp_path / "data.csv"
    path.write_text("Count\n12")
    index = tracker.build_evidence_note_index(
        project_id=first, cache_dir=tmp_path if cache else None
    )
    for pid in [first, other, first, other]:
        result = tracker.import_evidence_file(
            project_id=pid, file_path=path, evidence_note_index=index
        )
        assert result.note["project_id"] == pid
    assert sorted(note["project_id"] for note in api("GET", "/notes")) == sorted([first, other])


@pytest.mark.parametrize("kind", ["project", "question"])
def test_renames_free_the_old_name_but_preserve_the_original_records(tracker, api, kind):
    if kind == "project":
        create, field, options = tracker.get_or_create_project, "name", {}
    else:
        pid = tracker.get_or_create_project(name="Parent").id
        create, field, options = tracker.get_or_create_question, "text", {"project_id": pid}
    for name in ("First", "Second"):
        record = create(**options, **{field: "Original"})
        assert record.action == "created"
        api("PATCH", f"/{kind}s/{record.id}", **{field: name})
        assert create(**options, **{field: name}).id == record.id
    last = create(**options, **{field: "Original"})
    assert last.action == "created"
    assert create(**options, **{field: "Original"}).id == last.id
    assert {row[field] for row in api("GET", f"/{kind}s")} == {"First", "Second", "Original"}


def test_repeated_cli_note_can_add_context_and_commit_once(tracker, api, capsys):
    pid = tracker.get_or_create_project(name="Daily notes").id
    question = tracker.get_or_create_question(project_id=pid, text="Ready?")
    base = ["note", "--project", pid, "--text", "Entry 01\nObservation"]
    cli.main([*base, "--metadata", '{"batch":"A"}', "--target", f"project:{pid}"])
    submit = [
        *base,
        "--metadata",
        '{"count":2}',
        "--target",
        f"question:{question.id}",
        "--status",
        "committed",
    ]
    cli.main(submit)
    cli.main(submit)
    capsys.readouterr()
    with pytest.raises(SystemExit) as error:
        cli.main([*base, "--metadata", '{"count":3}'])
    assert error.value.code != 0
    assert "reviewed note" in capsys.readouterr().err
    [saved] = api("GET", f"/notes?project_id={pid}")
    assert saved["status"] == "committed"
    assert saved["metadata"] == {"batch": "A", "count": "2"}
    assert {t["entity_id"] for t in saved["targets"]} == {pid, question.id}


@pytest.mark.parametrize("channel", ["quick", "file"])
@pytest.mark.parametrize("decision", ["committed", "archived"])
def test_delivery_retry_leaves_review_intact_and_rejects_changed_bytes(
    tracker, api, tmp_path, channel, decision
):
    pid = tracker.get_or_create_project(name="Retry").id

    def send(text):
        if channel == "quick":
            return tracker.quick_capture(text, project_id=pid, client_capture_id="run")
        path = tmp_path / "data.csv"
        path.write_text(text)
        return tracker.upload_note_file(project_id=pid, file_path=path, client_capture_id="run")

    first = send("original")
    if decision == "committed":
        tracker.commit_note(first.id)
    else:
        api("POST", f"/notes/{first.id}/archive", reason="reviewed_not_relevant")
    reviewed = api("GET", f"/notes/{first.id}")
    assert send("original").id == first.id
    with pytest.raises(LTConflictError):
        send("changed")
    assert api("GET", f"/notes?project_id={pid}") == [reviewed]
    assert reviewed["status"] == decision


@pytest.mark.parametrize("kind", ["notes", "questions"])
def test_cli_lists_records_only_from_the_requested_project(kind, tracker, api, capsys):
    expected = {}
    for name in ("Lab A", "Lab B"):
        project = tracker.get_or_create_project(name=name).id
        if kind == "questions":
            expected[project] = {
                tracker.get_or_create_question(project_id=project, text=text).id
                for text in ("Which?", "Why?")
            }
        else:
            expected[project] = {
                api("POST", "/notes", project_id=project, raw_content=text)["note_id"]
                for text in ("Start", "Finish")
            }
    for project, record_ids in expected.items():
        cli.main([f"list-{kind}", "--project", project])
        rows = json.loads(capsys.readouterr().out)
        assert len(rows) == len(record_ids)
        assert {row[f"{kind[:-1]}_id"] for row in rows} == record_ids
        assert all(row["project_id"] == project for row in rows)


def test_cli_question_search_matches_both_text_and_status(tracker, capsys):
    project = tracker.get_or_create_project(name="Questions").id
    tracker.get_or_create_question(project_id=project, text="Other?", status="active")
    tracker.get_or_create_question(project_id=project, text="Which sample?", status="staged")
    match = tracker.get_or_create_question(project_id=project, text="Sample size?", status="active")

    cli.main(["list-questions", "--project", project, "--status", "active", "--search", "sample"])
    rows = json.loads(capsys.readouterr().out)
    assert [row["question_id"] for row in rows] == [match.id]


def test_cli_lists_only_notes_matching_the_requested_status(tracker, capsys):
    project = tracker.get_or_create_project(name="Notes").id
    tracker.quick_capture("Pending", project_id=project)
    match = tracker.upsert_note(project_id=project, content="Reviewed", status="committed")

    cli.main(["list-notes", "--project", project, "--status", "committed"])
    rows = json.loads(capsys.readouterr().out)
    assert [row["note_id"] for row in rows] == [match.id]


@pytest.mark.parametrize("kind", ["notes", "questions"])
def test_cli_lists_every_record_in_a_large_project(kind, capsys, monkeypatch):
    key = kind[:-1] + "_id"
    rows = [{key: str(i)} for i in range(205)]

    def page(request):
        offset = int(request.url.params.get("offset", 0))
        limit = min(200, int(request.url.params.get("limit", 50)))
        return httpx.Response(
            200,
            json={
                "data": rows[offset : offset + limit],
                "meta": {"total": len(rows), "offset": offset, "limit": limit},
            },
        )

    def connect():
        return LabTracker(base_url="http://testserver", transport=httpx.MockTransport(page))

    monkeypatch.setattr(LabTracker, "from_env", connect)
    cli.main([f"list-{kind}", "--project", "archive"])
    assert json.loads(capsys.readouterr().out) == rows


def test_both_clients_keep_shared_goals_scoped_and_include_direct_links(
    tracker, api, client, admin_auth_headers
):
    first, second, third = [tracker.get_or_create_project(name=name).id for name in "ABC"]
    direct, local, unrelated = [
        tracker.get_or_create_question(project_id=pid, text=f"Work in {pid}?").id
        for pid in (first, second, third)
    ]
    shared = api(
        "POST",
        "/goals",
        title="Joint",
        goal_type="paper",
        links=[
            {"entity_type": "project", "entity_id": second, "relation": "contributes_to"},
            {"entity_type": "question", "entity_id": direct, "relation": "addresses"},
        ],
    )["goal_id"]
    settings = MCPSettings(
        base_url="http://testserver", api_key=admin_auth_headers["Authorization"].split()[1]
    )
    with closing(LabTrackerAPIClient(settings, transport=client._transport)) as mcp:
        for with_extra_goal in (False, True):
            if with_extra_goal:
                api("POST", f"/projects/{second}/goals", title="Local", goal_type="paper")
            for reader in (mcp, tracker):
                rows = reader.next_questions()["data"]
                assert rows[0]["question"]["question_id"] == direct
                selected = [
                    row["question"]["question_id"]
                    for row in rows
                    if row["goal"]["goal_id"] == shared
                ]
                assert selected == [direct, local]
                assert all(row["question"]["question_id"] != unrelated for row in rows)


def test_a_pivot_reopens_work_until_another_answer_is_supported(
    tracker, api, client, admin_auth_headers
):
    pid = tracker.get_or_create_project(name="Active work").id
    qid = tracker.get_or_create_question(project_id=pid, text="Ready?", status="active").id
    api("POST", f"/projects/{pid}/goals", title="Paper", goal_type="paper")
    dataset = api(
        "POST",
        "/datasets",
        project_id=pid,
        primary_question_id=qid,
        status="committed",
        commit_manifest={"files": [{"path": "table.csv", "checksum": "abc"}]},
    )

    def answer(text):
        return api(
            "POST",
            "/claims",
            project_id=pid,
            statement=text,
            confidence=80,
            status="supported",
            answers_question_ids=[qid],
            supported_by_dataset_ids=[dataset["dataset_id"]],
        )["claim_id"]

    first = answer("Ready")
    settings = MCPSettings(
        base_url="http://testserver", api_key=admin_auth_headers["Authorization"].split()[1]
    )
    with closing(LabTrackerAPIClient(settings, transport=client._transport)) as mcp:

        def check(expected):
            for reader in [tracker, mcp]:
                rows = reader.next_questions(project_id=pid)["data"]
                assert [row["question"]["question_id"] for row in rows] == expected

        check([])
        api(
            "POST",
            "/exploration-nodes",
            project_id=pid,
            node_type="pivot",
            title="Follow-up",
            status="committed",
            trigger="Changed conditions",
            rationale="We need a fresh answer",
            target={"entity_type": "claim", "entity_id": first},
            invalidates_claim_id=first,
        )
        check([qid])
        answer("Ready after revision")
        check([])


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
        cli.main(["export", "--project", project, "--out", str(out), *options])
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
    cli.main(["export", "--project", pid, "--ara", "--out", str(tmp_path)])
    output = capsys.readouterr()
    assert json.loads(output.out)["identifier_root"] == "http://testserver"
    assert "LAB_TRACKER_BASE_URL" in output.err
    artifact = json.loads((tmp_path / f"{scope}-{root}.ara.jsonld").read_text())
    ids = {node["@id"].split("/")[-1] for node in artifact["layers"]["evidence"]["@graph"]}
    assert set(pairs[0]) <= ids
    assert ids.isdisjoint(pairs[1])
