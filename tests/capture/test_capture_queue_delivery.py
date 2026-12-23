"""Verify project destinations and saved evidence after queue delivery and retry."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from lab_tracker_client import (
    agent_session,
    cli,
    hpc,
    notebook_capture,
    repo,
    run_capture,
    session_context,
    watch,
    watch_touch,
)
from lab_tracker_client.pipeline_capture import PipelineRun, report_pipeline_run
from tests.support.capture import download_note, in_process_tracker


@pytest.fixture
def server(tmp_path, monkeypatch, client, admin_auth_headers):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    for key in list(os.environ):
        if key.startswith(
            ("SLURM_", "LAB_TRACKER_HPC_", "LAB_TRACKER_WATCH_", "LAB_TRACKER_REPO_")
        ):
            monkeypatch.delenv(key)
    for name in ("PROJECT_ID", "SESSION_ID", "SESSION_CONTEXT", "AGENT_HOOKS", "PIPELINE_CAPTURE"):
        monkeypatch.delenv("LAB_TRACKER_" + name, raising=False)

    def send(request):
        if request.url.path.endswith("/analysis-graph-drafts"):
            return httpx.Response(201, json={"data": {"change_set_id": "draft"}})
        return client._transport.handle_request(request)

    with in_process_tracker(client, admin_auth_headers, transport=httpx.MockTransport(send)) as lt:
        project = lt.get_or_create_project(name="First").id

        def download(note):
            return download_note(client, admin_auth_headers, note)

        yield lt, project, download


def _sync(lt, config):
    sync = hpc.sync_outbox if isinstance(config, hpc.HpcConfig) else watch.sync_outbox
    for _ in range(2):
        assert sync(lt, config)["errors"] == []


@pytest.mark.parametrize("source", ["notebook", "pipeline"])
def test_saving_the_same_page_or_run_in_two_projects_keeps_both(server, tmp_path, source):
    lt, first, download = server
    second = lt.get_or_create_project(name="Second").id
    for project, text in ((first, "first result"), (second, "second result")):
        if source == "notebook":
            notebook = tmp_path / "analysis.ipynb"
            notebook.write_text(
                json.dumps({"cells": [{"cell_type": "markdown", "source": [text]}]})
            )
            saved = notebook_capture.record_notebook_save(
                notebook, project_id=project, now=datetime(2025, 1, 1, tzinfo=timezone.utc)
            )
            outbox = Path(saved["event_path"]).parent
        else:
            run = PipelineRun(engine="generic", status="success", run_id="trial", summary=text)
            result = report_pipeline_run(run, project_id=project, drain=False)
            outbox = Path(result["outbox"])
    for _ in range(2):
        assert watch.sync_outbox_path(lt, outbox)["errors"] == []
    for project, text in ((first, b"first result"), (second, b"second result")):
        [note] = lt.list_notes(project_id=project)
        assert text in download(note)


@pytest.mark.parametrize("agent", [False, True])
def test_rebinding_after_a_watch_capture_cannot_redirect_its_file(server, tmp_path, agent):
    lt, first, download = server
    second = lt.get_or_create_project(name="Second").id
    folder = tmp_path / "output"
    folder.mkdir()
    path = folder / "scores.csv"
    path.write_bytes(b"score\n42")
    binding = tmp_path / "lt_ids.json"
    binding.write_text(json.dumps({"project_id": first}))
    config = watch.init_config(watches=[{"root": "output"}])
    if agent:
        watch_touch.touch(
            [str(path)], base=tmp_path, config_path=str(config.config_path), sync=False
        )
    else:
        assert watch.scan_configured(config)["errors"] == []
    binding.write_text(json.dumps({"project_id": second}))
    _sync(lt, config)
    [note] = lt.list_notes(project_id=first)
    assert download(note) == path.read_bytes()
    assert lt.list_notes(project_id=second) == []


@pytest.mark.parametrize(
    ("pattern", "subfolder"),
    [("batch/*.json", ""), ("batch/**/*.json", ""), ("batch/**/*.json", "nested/day")],
)
def test_agent_and_scheduled_scan_agree_on_nested_manifest_patterns(
    server, tmp_path, pattern, subfolder
):
    lt, project, download = server
    config = watch.init_config(
        project_id=project,
        watches=[{"root": "inbox", "mode": "manifest", "pattern": pattern}],
    )
    for name in ("batch", "ignored"):
        path = tmp_path / "inbox" / name / subfolder / "result.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"summary": f"{name} finished"}))
        watch_touch.touch(
            [str(path)], base=tmp_path, config_path=str(config.config_path), sync=False
        )
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    assert b"batch finished" in download(note)
    assert not watch.scan_configured(config)["errors"]
    _sync(lt, config)
    assert [n.id for n in lt.list_notes(project_id=project)] == [note.id]


@pytest.mark.parametrize("old_queue", [False, True])
def test_manifest_cannot_request_a_draft_but_the_user_can(
    server, tmp_path, client, admin_auth_headers, old_queue
):
    lt, project, _ = server
    folder = tmp_path / "inbox"
    folder.mkdir()
    path = folder / "lab-tracker-evidence.json"
    path.write_text(json.dumps({"summary": "Results", "payload": {"request_draft": True}}))
    config = watch.init_config(project_id=project)
    assert watch.scan_watch(config, root=folder, mode="manifest")["errors"] == []
    if old_queue:
        # An older client copied the untrusted draft request into the queue.
        [queued] = config.outbox_path().glob("*.json")
        previous = json.loads(queued.read_text())
        previous["payload"]["request_draft"] = True
        queued.write_text(json.dumps(previous))
    drafts = []

    def local(request):
        if request.method == "POST" and request.url.path.endswith("/analysis-graph-drafts"):
            drafts.append(request.url.path)
            return httpx.Response(201, json={"data": {"change_set_id": "draft"}})
        return client._transport.handle_request(request)

    with in_process_tracker(
        client, admin_auth_headers, transport=httpx.MockTransport(local)
    ) as destination:
        _sync(destination, config)
        [note] = lt.list_notes(project_id=project)
        assert note["status"] == "staged"
        assert drafts == []
        assert not watch.sync_outbox(destination, config, request_draft=True)["errors"]
        assert drafts == [f"/notes/{note.id}/analysis-graph-drafts"]


@pytest.mark.parametrize(
    "route", [pytest.param("scheduler", id="hpc-scheduler"), "hpc-manifest", "watch-manifest"]
)
def test_queued_and_delivered_logs_omit_authorization_values(server, tmp_path, route):
    lt, project, download = server
    log = "Authorization: Bearer fake-example-value\njob complete"
    if route == "watch-manifest":
        config = watch.init_config(project_id=project)
        path = tmp_path / "lab-tracker-evidence.json"
        path.write_text(json.dumps({"log_excerpt": log}))
        assert not watch.scan_watch(config, root=tmp_path, mode="manifest")["errors"]
    else:
        config = hpc.init_config(project_id=project, cluster="example")
        if route == "scheduler":
            script = tmp_path / "demo.py"
            script.write_text(f"print({log!r})")
            hpc.run_submit_command(config, [sys.executable, str(script)])
        else:
            manifest = tmp_path / "result.json"
            manifest.write_text(json.dumps({"log_excerpt": log}))
            hpc.finish_event(config, manifest=manifest)

    [queued] = config.outbox_path().glob("*.json")
    assert "fake-example-value" not in queued.read_text()
    # Replay a pre-upgrade event that still contains the original text.
    queued.write_text(json.dumps({**json.loads(queued.read_text()), "log_excerpt": log}))
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    text = download(note)
    assert b"job complete" in text
    assert b"fake-example-value" not in text


def test_manual_hpc_finish_stays_in_the_submitted_project(server, tmp_path, monkeypatch):
    lt, default, _ = server
    chosen = lt.get_or_create_project(name="Selected").id
    config = hpc.init_config(project_id=default, cluster="example")
    # The local command prints a job ID without contacting a scheduler.
    hpc.run_submit_command(
        config, [sys.executable, "-c", "print('Submitted batch job 12345')"], project_id=chosen
    )
    monkeypatch.setenv("SLURM_JOB_ID", "12345")
    monkeypatch.setenv("SLURM_SUBMIT_DIR", str(tmp_path))
    hpc.begin_event(config)
    hpc.finish_event(config, exit_code=0)
    _sync(lt, config)
    notes = lt.list_notes(project_id=chosen)
    assert sorted(n["metadata"]["hpc_event_type"] for n in notes) == ["begin", "finish", "submit"]
    assert lt.list_notes(project_id=default) == []


def test_hpc_finish_preserves_the_source_of_the_question(server, tmp_path):
    lt, project, _ = server
    question = lt.get_or_create_question(project_id=project, text="Repeatable?").id
    config = hpc.init_config(project_id=project, cluster="example", default_question_id=question)
    manifest = tmp_path / "finish.json"
    for data in ({"run_id": "default"}, {"run_id": "named", "question_id": question}):
        manifest.write_text(json.dumps(data))
        hpc.finish_event(config, manifest=manifest, exit_code=0)
    _sync(lt, config)
    fields = [n["metadata"] for n in lt.list_notes(project_id=project)]
    assert {m["hpc_run_id"]: m["declared_target_source"] for m in fields} == {
        "default": "config_default",
        "named": "explicit",
    }


@pytest.mark.parametrize("old_queue", [False, True])
def test_hpc_manifests_in_different_folders_arrive_once_each(server, tmp_path, old_queue):
    lt, project, download = server
    config = hpc.init_config(project_id=project, cluster="example")
    root = tmp_path / "runs"
    for name in ("first", "second"):
        folder = root / name / "results"
        folder.mkdir(parents=True)
        path = folder / "lab-tracker-hpc-run.json"
        path.write_text('{"summary": "completed"}')
        if name == "first" and old_queue:
            # An older client used only the folder name and the content hash.
            old = hpc.make_event(
                config,
                event_type="finish",
                run_id="results",
                event_id="watch-" + hashlib.sha256(path.read_bytes()).hexdigest()[:16],
                source={"manifest_uri": path.as_uri()},
                cwd=folder,
                summary="completed",
            )
            hpc.write_event(old, config.outbox_path())
    for _ in range(2):
        assert not hpc.watch_manifests(config, root=root)["errors"]
        _sync(lt, config)
    reports = [download(n) for n in lt.list_notes(project_id=project)]
    assert len(reports) == 2
    for label in (b"first/results", b"second/results"):
        assert sum(label in report for report in reports) == 1


def test_hpc_scan_leaves_linked_manifests_out_of_the_project(server, tmp_path):
    lt, project, download = server
    config = hpc.init_config(project_id=project, cluster="example")
    runs = tmp_path / "runs"
    runs.mkdir()
    name = "lab-tracker-hpc-run.json"
    (runs / name).write_text('{"summary": "Included result"}')
    archive = tmp_path / "archive.json"
    archive.write_text('{"summary": "Another project"}')
    (runs / "older").mkdir()
    try:
        (runs / "older" / name).symlink_to(archive)
    except OSError as exc:
        pytest.skip(f"File links unavailable: {exc}")

    assert hpc.watch_manifests(config, root=runs)["errors"] == []
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    assert b"Included result" in download(note)


def test_touch_then_rescan_honors_exclusions_and_refreshes_the_modification_time(server, tmp_path):
    lt, project, download = server
    folder = tmp_path / "out"
    folder.mkdir()
    config = watch.init_config(
        project_id=project, watches=[{"root": "out", "exclude": "*.txt,*.bak"}]
    )
    result, excluded = folder / "summary.csv", folder / "private.txt"
    result.write_bytes(b"summary")
    excluded.write_bytes(b"private")
    watch_touch.touch(
        [str(result), str(excluded)], base=tmp_path, config_path=str(config.config_path), sync=False
    )
    stat = result.stat()
    os.utime(result, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert not watch.scan_configured(config)["errors"]
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    assert download(note) == b"summary"


def test_manifest_keeps_the_configured_session_and_its_actual_status(
    server, tmp_path, client, admin_auth_headers
):
    lt, project, _ = server
    session = client.post(
        "/sessions",
        json={"project_id": project, "session_type": "operational"},
        headers=admin_auth_headers,
    ).json()["data"]["session_id"]
    folder = tmp_path / "inbox"
    folder.mkdir()
    extra = {"watch_project_id": "other", "watch_manifest_status": "success", "sample": "trial"}
    (folder / "lab-tracker-evidence.json").write_text(
        json.dumps({"status": "failed", "payload": {"metadata": extra}})
    )
    watch.add_watch(
        root="inbox",
        mode="manifest",
        project_id=project,
        session_id="LT-" + session_context.encode_session_link_code(session),
    )
    config = watch.load_config()
    assert not watch.scan_configured(config)["errors"]
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    assert note["targets"] == [{"entity_type": "session", "entity_id": session}]
    fields = note["metadata"]
    assert fields["declared_target_source"] == "explicit"
    assert fields["watch_project_id"] == project
    assert fields["watch_manifest_status"] == "failed"
    assert fields["sample"] == "trial"


@pytest.mark.parametrize(
    "route", [pytest.param("scheduler", id="hpc-scheduler"), "hpc-manifest", "watch-manifest"]
)
def test_secrets_stay_out_of_saved_commands_and_artifact_links(server, tmp_path, route):
    lt, project, download = server
    script = tmp_path / "submit.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "Path('args.json').write_text(json.dumps(sys.argv[1:]))\n"
        "print('Submitted batch job 12345')"
    )
    args = ["--token", "demo-private-value", "--label", "pilot", "one", "", "three"]
    command = [sys.executable, str(script), *args]
    uri = "https://archive.invalid/summary.csv?token=demo-private-value"
    raw = {}
    if route != "scheduler":
        raw["artifacts"] = [{"uri": uri, "title": uri.rsplit("/", 1)[1]}]
    if route != "watch-manifest":
        raw["command"] = command
    path = tmp_path / "lab-tracker-evidence.json"
    path.write_text(json.dumps(raw))
    if route == "watch-manifest":
        config = watch.init_config(project_id=project)
        assert not watch.scan_watch(config, mode="manifest", root=tmp_path)["errors"]
    else:
        config = hpc.init_config(project_id=project, cluster="example")
        if route == "scheduler":
            hpc.run_submit_command(config, command)
            assert json.loads((tmp_path / "args.json").read_text()) == args
        else:
            hpc.finish_event(config, manifest=path)

    [queued] = config.outbox_path().glob("*.json")
    assert "demo-private-value" not in queued.read_text()
    # An existing queue may predate redaction at capture time.
    queued.write_text(json.dumps({**json.loads(queued.read_text()), **raw}))
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    body = download(note)
    assert b"demo-private-value" not in body
    if "artifacts" in raw:
        assert b"archive.invalid/summary.csv" in body
    if "command" in raw:
        assert b"pilot" in body


@pytest.mark.parametrize("manual", [False, True])
def test_hpc_finish_survives_scheduler_banner_and_config_change(
    server, tmp_path, monkeypatch, manual
):
    lt, project, download = server
    other = lt.get_or_create_project(name="Other").id
    default = lt.get_or_create_question(project_id=project, text="Default?").id
    chosen = lt.get_or_create_question(project_id=project, text="Chosen?").id
    config = hpc.init_config(project_id=project, cluster="example", default_question_id=default)
    submit = hpc.run_submit_command(
        config,
        [
            sys.executable,
            "-c",
            "import os; print('Loading scheduler'); print('Submitted batch job 12345'); "
            r"os.write(2, b'queue warning: \xff\n')",
        ],
        question_id=chosen if manual else None,
    )
    config = hpc.init_config(project_id=other, cluster="other-site", force=True)
    monkeypatch.setenv("SLURM_JOB_ID", "12345")
    monkeypatch.setenv("SLURM_SUBMIT_DIR", str(tmp_path))
    hpc.begin_event(config)
    if manual:
        hpc.finish_event(config, exit_code=0)
    hpc.epilog_finish(exit_code=0)
    _sync(lt, config)
    assert not lt.list_notes(project_id=other)
    notes = lt.list_notes(project_id=project)
    assert sorted(n["metadata"]["hpc_event_type"] for n in notes) == ["begin", "finish", "submit"]
    for note in notes:
        fields = note["metadata"]
        assert fields["hpc_job_id"] == "12345"
        assert fields["hpc_run_id"] == submit["run_id"]
        assert fields["hpc_cluster"] == "example"
        assert b"Cluster: example" in download(note)
        if fields["hpc_event_type"] == "finish":
            assert int(fields["hpc_exit_code"]) == 0
            assert b"Exit code: 0" in download(note)
        assert note["targets"] == [
            {"entity_type": "question", "entity_id": chosen if manual else default}
        ]
        assert fields["declared_target_source"] == ("explicit" if manual else "config_default")
    monkeypatch.delenv("SLURM_JOB_ID")
    hpc.begin_event(config)
    _sync(lt, config)
    [later] = lt.list_notes(project_id=other)
    assert later["metadata"]["hpc_cluster"] == "other-site"


def test_hpc_tasks_sharing_a_manifest_keep_separate_results(server, tmp_path, monkeypatch):
    lt, project, download = server
    config = hpc.init_config(project_id=project, cluster="example")
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"summary": "Batch results"}))
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "12345")
    expected = {"3": (0, "completed"), "4": (12, "failed")}
    for task in ("3", "4", "3"):
        monkeypatch.setenv("SLURM_ARRAY_TASK_ID", task)
        monkeypatch.setenv("SLURM_JOB_ID", f"1235{task}")
        hpc.finish_event(config, run_id="trial", manifest=path, exit_code=expected[task][0])
    _sync(lt, config)
    notes = lt.list_notes(project_id=project)
    assert sorted(note["metadata"]["hpc_array_task_id"] for note in notes) == sorted(expected)
    for note in notes:
        task = note["metadata"]["hpc_array_task_id"]
        code, state = expected[task]
        report = download(note).decode()
        assert f"Array task ID: {task}" in report
        assert f"Exit code: {code}" in report
        assert f"State: {state}" in report


@pytest.mark.parametrize("other_scope", ["cluster", "project", "array_task"])
def test_hpc_epilog_ignores_a_different_jobs_finish_in_the_same_queue(
    server, tmp_path, monkeypatch, other_scope
):
    lt, project, download = server
    config = hpc.init_config(project_id=project, cluster="default")
    submit = hpc.run_submit_command(config, [sys.executable, "-c", "print('12345;west')"])
    other_project = (
        lt.get_or_create_project(name="Other").id if other_scope == "project" else project
    )
    scheduler = {"cluster": "east" if other_scope == "cluster" else "west", "exit_code": 9}
    if other_scope == "array_task":
        scheduler["array_task_id"] = "1"
    (tmp_path / "lab-tracker-hpc-run.json").write_text(
        json.dumps(
            {
                "run_id": submit["run_id"],
                "project_id": other_project,
                "scheduler": scheduler,
            }
        )
    )
    assert hpc.watch_manifests(config, root=tmp_path)["errors"] == []
    monkeypatch.setenv("SLURM_JOB_ID", "12345")
    monkeypatch.setenv("SLURM_CLUSTER_NAME", "west")
    monkeypatch.setenv("SLURM_SUBMIT_DIR", str(tmp_path))
    for _ in range(2):
        hpc.epilog_finish(exit_code=0)
    _sync(lt, config)
    finishes = [
        note
        for owner in {project, other_project}
        for note in lt.list_notes(project_id=owner)
        if note["metadata"]["hpc_event_type"] == "finish"
    ]
    assert sorted(int(n["metadata"]["hpc_exit_code"]) for n in finishes) == [0, 9]
    [finished] = [n for n in finishes if int(n["metadata"]["hpc_exit_code"]) == 0]
    assert finished["project_id"] == project
    assert finished["metadata"]["hpc_cluster"] == "west"
    assert b"Exit code: 0" in download(finished)


def test_hpc_cluster_local_ids_survive_repeat_imports_in_a_shared_outbox(server, tmp_path):
    lt, project, download = server
    config = hpc.init_config(project_id=project, cluster="default")
    for cluster, result in (("east", "completed"), ("west", "failed")):
        folder = tmp_path / cluster
        folder.mkdir()
        (folder / "lab-tracker-hpc-run.json").write_text(
            json.dumps(
                {
                    "run_id": "batch-42",
                    "event_id": "result",
                    "scheduler": {"cluster": cluster, "state": result},
                }
            )
        )
    for _ in range(2):
        assert hpc.watch_manifests(config, root=tmp_path)["errors"] == []
        _sync(lt, config)
    notes = lt.list_notes(project_id=project)
    assert sorted(n["metadata"]["hpc_cluster"] for n in notes) == ["east", "west"]
    for note in notes:
        cluster = note["metadata"]["hpc_cluster"]
        state = "completed" if cluster == "east" else "failed"
        assert f"State: {state}" in download(note).decode()


@pytest.mark.parametrize("route", ["finish", "watch"])
@pytest.mark.parametrize(("code", "state"), [(0, "completed"), ("0", "completed"), (12, "failed")])
def test_hpc_manifest_exit_code_sets_the_finished_job_state(server, tmp_path, route, code, state):
    lt, project, download = server
    config = hpc.init_config(project_id=project, cluster="example")
    path = tmp_path / "lab-tracker-hpc-run.json"
    path.write_text(json.dumps({"scheduler": {"exit_code": code}}))
    if route == "watch":
        assert hpc.watch_manifests(config, root=tmp_path)["errors"] == []
    else:
        hpc.finish_event(config, manifest=path)
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    assert int(note["metadata"]["hpc_exit_code"]) == int(code)
    assert note["metadata"]["hpc_state"] == state
    assert f"State: {state}" in download(note).decode()


def test_agent_reports_the_failed_test_in_each_project_and_ignores_echo(server, tmp_path):
    lt, first, download = server
    second = lt.get_or_create_project(name="Second").id
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    transcript = tmp_path / "messages.jsonl"
    records = [{"type": "user", "message": {"content": "Please test this."}}]
    for key, command, result in (
        ("check", ".venv/bin/pytest -q", "1 failed in 1.00s"),
        ("say", "echo pytest", "pytest"),
    ):
        call = {"type": "tool_use", "id": key, "name": "Bash", "input": {"command": command}}
        reply = {"type": "tool_result", "tool_use_id": key, "content": result}
        records.append({"type": "assistant", "message": {"id": key, "content": [call]}})
        records.append({"type": "user", "message": {"content": [reply]}})
    transcript.write_text("".join(json.dumps(record) + "\n" for record in records))
    for project in (first, second):
        saved = agent_session.capture_session_end(
            {"hook_event_name": "SessionEnd", "cwd": str(tmp_path)},
            agent_session.SessionEndOptions(
                project_id=project,
                transcript=str(transcript),
                session_id="a-1",
                min_prompts=1,
                sync=False,
            ),
        )
    for _ in range(2):
        assert not watch.sync_outbox_path(lt, saved["outbox"])["errors"]
    for project in (first, second):
        [note] = lt.list_notes(project_id=project)
        assert int(note["metadata"]["agent_check_count"]) == 1
        assert int(note["metadata"]["agent_checks_failed_count"]) == 1
        assert b"1 failed in 1.00s" in download(note)


def test_repo_finish_from_child_records_environment_at_checkout_root(
    server, tmp_path, monkeypatch, capsys
):
    lt, project, _ = server
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "requirements.txt").write_text("example==1")
    config = repo.init_config(project_id=project)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    cli.main(["repo", "finish", "--summary", "completed"])
    capsys.readouterr()
    assert not repo.sync_outbox(lt, config)["errors"]
    [note] = lt.list_notes(project_id=project)
    assert note["metadata"]["repo_environment_files"] == "requirements.txt"
    assert note["metadata"]["repo_environment_hash"].startswith("sha256:")


def test_run_does_not_claim_files_from_a_linked_archive_as_new_outputs(server, tmp_path):
    lt, project, download = server
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "existing.csv").write_bytes(b"old result")
    config = watch.init_config(project_id=project)
    script = tmp_path / "rotate.py"
    script.write_text(
        "from pathlib import Path\n"
        "Path('results').symlink_to(Path('archive').resolve(), target_is_directory=True)"
    )
    assert (
        run_capture.run_command(
            [sys.executable, str(script)],
            run_capture.RunOptions(project_id=project, outputs=("results",), drain=False),
        )
        == 0
    )
    _sync(lt, config)
    [note] = lt.list_notes(project_id=project)
    assert (tmp_path / "results/existing.csv").read_bytes() == b"old result"
    assert b"existing.csv" not in download(note)
    assert int(note["metadata"]["run_output_count"]) == 0


def test_two_sessions_can_capture_the_same_file(server, client, admin_auth_headers, tmp_path):
    tracker, project, _ = server
    client.headers.update(admin_auth_headers)
    sessions = []
    folder = tmp_path / "outputs"
    folder.mkdir()
    (folder / "result.csv").write_bytes(b"same")
    config = watch.init_config(project_id=project)
    for _ in range(2):
        saved = client.post(
            "/sessions", json={"project_id": project, "session_type": "operational"}
        )
        assert saved.is_success, saved.text
        session = saved.json()["data"]["session_id"]
        sessions.append(session)
        scan = watch.scan_watch(
            config,
            mode="files",
            root=folder,
            sink=watch.SINK_ACQUISITION_OUTPUT,
            session_id=session,
        )
        assert not scan["errors"]
    _sync(tracker, config)
    for session in sessions:
        (output,) = client.get(f"/sessions/{session}/outputs").json()["data"]
        assert output["file_path"] == "result.csv"
        assert output["checksum"] == hashlib.sha256(b"same").hexdigest()


def test_run_report_matches_each_output_to_its_own_checksum(server, tmp_path):
    tracker, project, download = server
    script = tmp_path / "produce.py"
    script.write_text("""from pathlib import Path
Path("results").mkdir()
for name in ["alpha", "beta"]:
    Path("results", name).write_text(name)
""")
    assert (
        run_capture.run_command(
            [sys.executable, str(script)],
            run_capture.RunOptions(project_id=project, outputs=("results",), drain=False),
        )
        == 0
    )
    outbox = tmp_path / ".lab-tracker/outbox/watch"
    assert not watch.sync_outbox_path(tracker, outbox)["errors"]
    (note,) = tracker.list_notes(project_id=project)
    lines = download(note).decode().splitlines()
    for name in ("alpha", "beta"):
        (detail,) = [line for line in lines if "results/" + name in line]
        assert hashlib.sha256(name.encode()).hexdigest() in detail
