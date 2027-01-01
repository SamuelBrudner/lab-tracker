"""Check the actual notebook and pipeline notes after an offline sync and retry."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lab_tracker_client import cli, notebook_capture, watch
from lab_tracker_client.integrations import snakemake
from lab_tracker_client.integrations.kedro import LabTrackerHooks
from lab_tracker_client.pipeline_capture import PipelineRun, report_pipeline_run
from tests.support.capture import download_note, in_process_tracker


@pytest.fixture
def delivery(client, admin_auth_headers, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "config"))
    for name in (
        "WATCH_OUTBOX",
        "WATCH_CONFIG",
        "SESSION_ID",
        "SESSION_CONTEXT",
        "PIPELINE_CAPTURE",
    ):
        monkeypatch.delenv(f"LAB_TRACKER_{name}", raising=False)
    with in_process_tracker(client, admin_auth_headers) as lt:
        project = lt.get_or_create_project(name="Captures").id

        def download(*outboxes):
            for _ in range(2):
                for outbox in outboxes:
                    assert watch.sync_outbox_path(lt, outbox)["errors"] == []
            return [
                (note["metadata"], download_note(client, admin_auth_headers, note).decode())
                for note in lt.list_notes(project_id=project)
            ]

        yield project, download


def test_same_named_notebooks_in_separate_folders_each_get_a_daily_page(tmp_path, delivery):
    project, download = delivery
    outboxes = []
    for name in ("first", "second"):
        path = tmp_path / name / "analysis.ipynb"
        path.parent.mkdir()
        page = {"cells": [{"cell_type": "markdown", "source": [f"{name} result"]}]}
        path.write_text(json.dumps(page), encoding="utf-8")
        saved = notebook_capture.record_notebook_save(
            path, project_id=project, now=datetime(2025, 1, 12, tzinfo=timezone.utc)
        )
        outboxes.append(Path(saved["event_path"]).parent)
    notes = download(*outboxes)
    assert len(notes) == 2
    for name in ("first", "second"):
        assert sum(f"{name} result" in text for _, text in notes) == 1


def _report(project, capsys, *args):
    cli.main(["pipeline", *args, "--project", project, "--no-drain"])
    return Path(json.loads(capsys.readouterr().out)["outbox"])


def test_downloaded_pipeline_log_keeps_results_without_command_passwords(
    tmp_path, delivery, capsys
):
    project, download = delivery
    log = tmp_path / "run.log"
    log.write_text(
        'curl -u "alice:private one" https://example.invalid\n'
        "mysql -p'private two' reports\n"
        'docker login -p "private three" images.invalid\n'
        "sshpass -p 'private four' ssh example.invalid\n"
        "Counted 4 rows.\n"
    )
    outbox = _report(project, capsys, "report", "--log", str(log))
    [(_, note)] = download(outbox)
    assert "private " not in note
    for visible in ("alice", "reports", "images.invalid", "ssh example.invalid", "Counted 4 rows."):
        assert visible in note


def test_notebook_image_reference_keeps_the_paragraph_below_it(tmp_path, delivery):
    project, download = delivery
    notebook = tmp_path / "summary.ipynb"
    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42Y"
        "AAAAASUVORK5CYII="
    )
    text = f"![plot][fig]\n\n[fig]: data:image/png;base64,{png}\n\nThis explains the result."
    notebook.write_text(json.dumps({"cells": [{"cell_type": "markdown", "source": [text]}]}))
    page = notebook_capture.record_notebook_save(
        notebook, project_id=project, now=datetime(2025, 1, 12, tzinfo=timezone.utc)
    )
    [(_, body)] = download(Path(page["event_path"]).parent)
    assert "This explains the result." in body
    assert png not in body


@pytest.mark.parametrize(
    ("field", "hidden", "visible"),
    [
        (
            "[run](https://[::1]/runs?record=private#fragment)",
            "record=private",
            "[run](https://[::1]/runs)",
        ),
        (
            "[image](https://example.invalid/run(2)?key=sample#private)",
            "key=sample",
            "[image](https://example.invalid/run(2))",
        ),
        ("Authorization: Bearer demo-credential", "demo-credential", "Authorization"),
        ('api_key="private result"', "private result", "api_key"),
        ("![plot](data:image/png;name=plot.png;base64,cHJpdmF0ZQ==)", "cHJpdmF0ZQ==", "![plot]"),
        ("![plot](DATA:IMAGE/SVG+XML,%3Csvg%3Eprivate%3C/svg%3E)", "%3Csvg%3E", "![plot]"),
        ("![](data:image/PNG;BASE64,cGl4ZWxz)", "cGl4ZWxz", "![]"),
    ],
    ids=["ipv6", "parentheses", "header", "key", "named-image", "svg", "uppercase"],
)
def test_notebook_page_keeps_explanations_without_embedded_files_or_credentials(
    tmp_path, delivery, field, hidden, visible
):
    project, download = delivery
    path = tmp_path / "report.ipynb"
    text = f"Ran experiment 2.\n\n{field}\n\nFound 12 rows."
    path.write_text(json.dumps({"cells": [{"cell_type": "markdown", "source": text}]}))
    saved = notebook_capture.record_notebook_save(
        path, project_id=project, now=datetime(2025, 1, 12, tzinfo=timezone.utc)
    )
    page = Path(saved["event_path"])
    queued = page.read_text()
    [(metadata, body)] = download(page.parent)
    assert "Ran experiment 2." in body and "Found 12 rows." in body
    assert metadata["notebook_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert visible in body
    assert "#fragment" not in body and "#private" not in body
    assert hidden not in body
    assert hidden not in queued


@pytest.mark.parametrize("when", ["at-save", "after-save"])
def test_notebook_delivery_checks_known_credentials_even_after_an_offline_save(
    tmp_path, delivery, monkeypatch, when
):
    project, download = delivery
    path = tmp_path / "report.ipynb"
    secret = "temporary-demo-value"
    contents = {
        "metadata": {"kernelspec": {"name": secret, "display_name": secret, "language": secret}},
        "cells": [{"cell_type": "markdown", "source": f"Totals: 18\nCopy {secret}"}],
    }
    path.write_text(json.dumps(contents))
    if when == "at-save":
        monkeypatch.setenv("LAB_TRACKER_TOKEN", secret)
    saved = notebook_capture.record_notebook_save(
        path, project_id=project, now=datetime(2025, 1, 12, tzinfo=timezone.utc)
    )
    page = Path(saved["event_path"])
    if when == "after-save":
        monkeypatch.setenv("LAB_TRACKER_TOKEN", secret)
    else:
        assert secret not in page.read_text()
        monkeypatch.delenv("LAB_TRACKER_TOKEN")
    [(metadata, body)] = download(page.parent)
    assert "Totals: 18" in body
    assert secret not in body
    assert secret not in json.dumps(metadata)
    assert secret not in page.read_text()


def test_notebook_credential_is_removed_before_the_markdown_limit(tmp_path, delivery, monkeypatch):
    project, download = delivery
    path = tmp_path / "report.ipynb"
    secret = "unpublished-value-that-crosses-the-limit"
    monkeypatch.setenv("LAB_TRACKER_TOKEN", secret)
    text = "A" * (notebook_capture.NOTEBOOK_MARKDOWN_MAX_CHARS - 20) + " " + secret
    path.write_text(json.dumps({"cells": [{"cell_type": "markdown", "source": text}]}))
    saved = notebook_capture.record_notebook_save(
        path, project_id=project, now=datetime(2025, 1, 12, tzinfo=timezone.utc)
    )
    page = Path(saved["event_path"])
    [(_, body)] = download(page.parent)
    assert "AAAA" in body
    assert "unpublished-value" not in body
    assert "unpublished-value" not in page.read_text()


def test_kedro_remote_output_keeps_the_location_without_the_query(tmp_path, delivery):
    project, download = delivery
    hook = LabTrackerHooks(project=project, drain=False)
    hook.after_pipeline_run(
        run_params={"session_id": "trial", "project_path": str(tmp_path)},
        run_result={},
        pipeline=SimpleNamespace(inputs=set, outputs=lambda: {"scores"}),
        catalog={"scores": SimpleNamespace(filepath="https://data.invalid/a.csv?token=fake-value")},
    )
    [(_, body)] = download(Path(hook.last_result["outbox"]))
    assert "scores" in body and "data.invalid/a.csv" in body
    assert "fake-value" not in body


def test_remote_file_uri_does_not_claim_the_local_copys_hash(tmp_path, delivery, capsys):
    project, download = delivery
    path = tmp_path / "scores.csv"
    path.write_bytes(b"local copy")
    remote = path.as_uri().replace("file://", "file://archive.invalid")
    outbox = _report(project, capsys, "report", "--output", remote)
    [(_, body)] = download(outbox)
    assert remote in body
    assert hashlib.sha256(path.read_bytes()).hexdigest() not in body


def test_extra_metadata_cannot_hide_a_failed_run(delivery):
    project, download = delivery
    run = PipelineRun(
        engine="generic",
        status="error",
        run_id="trial",
        metadata={"status": "success", "pipeline_run_id": "other", "batch": "morning"},
    )
    result = report_pipeline_run(run, project_id=project, drain=False)
    [(fields, body)] = download(Path(result["outbox"]))
    assert "Status: error" in body and "trial" in body
    assert fields["pipeline_status"] == "error"
    assert fields["pipeline_run_id"] == "trial"
    assert fields["pipeline_batch"] == "morning"


@pytest.mark.parametrize("workflow,task", [("error", "COMPLETED"), ("success", "FAILED")])
def test_nextflow_saves_the_explicit_workflow_status_and_the_task_result(
    tmp_path, delivery, capsys, workflow, task
):
    project, download = delivery
    trace = tmp_path / "trace.tsv"
    trace.write_text(f"name\tstatus\nprepare\t{task}\n")
    outbox = _report(project, capsys, "nextflow", "--trace", str(trace), "--status", workflow)
    [(fields, report)] = download(outbox)
    assert fields["pipeline_status"] == workflow
    assert f"Status: {workflow}" in report
    assert int(fields["pipeline_nextflow_task_count"]) == 1
    assert int(fields["pipeline_nextflow_failed_count"]) == int(task == "FAILED")
    assert f"1 {task.lower()}" in report


def test_nextflow_retries_only_replace_their_own_process(tmp_path, delivery, capsys):
    project, download = delivery
    trace = tmp_path / "trace.tsv"
    trace.write_text(
        "task_id\tname\tprocess\tstatus\texit\tattempt\n"
        "1\tsample 1\ttrim\tFAILED\t4\t1\n"
        "2\tsample 1\talign\tFAILED\t2\t1\n"
        "3\tsample 1\talign\tCOMPLETED\t0\t2\n"
    )
    outbox = _report(project, capsys, "nextflow", "--trace", str(trace))
    [(fields, report)] = download(outbox)
    assert fields["pipeline_status"] == "error"
    assert int(fields["pipeline_nextflow_task_count"]) == 2
    assert int(fields["pipeline_nextflow_failed_count"]) == 1
    assert "Process `trim`: 1 failed" in report
    assert "Process `align`: 1 completed" in report
    assert "Retried attempts: 1" in report


def test_nextflow_spans_a_clock_change_in_elapsed_order(tmp_path, delivery, capsys):
    project, download = delivery
    trace = tmp_path / "trace.tsv"
    trace.write_text(
        "name\tstatus\tsubmit\tcomplete\n"
        "a\tCOMPLETED\t2025-11-02T01:50:00-04:00\t2025-11-02T01:55:00-04:00\n"
        "b\tCOMPLETED\t2025-11-02T01:01:00-05:00\t2025-11-02T01:05:00-05:00\n"
    )
    outbox = _report(project, capsys, "nextflow", "--trace", str(trace))
    [(fields, _)] = download(outbox)
    assert fields["pipeline_started_at"] == "2025-11-02T05:50:00+00:00"
    assert fields["pipeline_ended_at"] == "2025-11-02T06:05:00+00:00"


def test_local_pipelines_in_same_named_folders_deliver_separate_runs(tmp_path, delivery, capsys):
    project, download = delivery
    outboxes = []
    for label in ("first", "second"):
        cwd = tmp_path / label / "results"
        cwd.mkdir(parents=True)
        outboxes.append(
            _report(
                project,
                capsys,
                "report",
                "--cwd",
                str(cwd),
                "--run-id",
                "batch-1",
                "--summary",
                f"{label} run",
            )
        )
    notes = download(*outboxes)
    assert len(notes) == 2
    for label in ("first run", "second run"):
        assert sum(label in text for _, text in notes) == 1


def test_pre_upgrade_pipeline_replay_only_reuses_the_original_folder(
    tmp_path, delivery, capsys, monkeypatch
):
    project, download = delivery
    outbox = tmp_path / "shared"
    monkeypatch.setenv("LAB_TRACKER_WATCH_OUTBOX", str(outbox))
    first = tmp_path / "a" / "results"
    second = tmp_path / "b" / "results"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    # An existing event from the client that used only the folder name.
    prior = watch.make_event(
        capture_id="pipeline-generic-batch-1",
        event_id="run-8d46f27fc08505f1",
        capture_kind="pipeline_run",
        adapter="lt-pipeline",
        sink="staged-note",
        source={
            "provider": "pipeline",
            "uri": first.as_uri(),
            "external_id": "pipeline:generic:local:results:batch-1",
            "checkout": str(first),
        },
        context={"project_id": project},
        payload={"body": "original report"},
    )
    watch.write_event(prior, outbox)
    for cwd in (first, second):
        _report(project, capsys, "report", "--cwd", str(cwd), "--run-id", "batch-1")
    notes = download(outbox)
    assert len(notes) == 2
    assert any(text == "original report" for _, text in notes)
    assert any(str(second) in text for _, text in notes)


def test_pipeline_hashes_the_exact_file_named_by_a_uri(tmp_path, delivery, capsys):
    project, download = delivery
    declared = tmp_path / "run%20a.txt"
    declared.write_bytes(b"declared")
    (tmp_path / "run a.txt").write_bytes(b"unrelated")
    outbox = _report(project, capsys, "report", "--output", declared.as_uri())
    [(_, text)] = download(outbox)
    assert declared.name in text
    assert hashlib.sha256(declared.read_bytes()).hexdigest() in text


@pytest.mark.parametrize("prefix_length", [200, 2_000])
def test_long_run_ids_with_a_shared_prefix_each_arrive_once(delivery, capsys, prefix_length):
    project, download = delivery
    run_ids = ["r" * prefix_length + suffix for suffix in ("A", "B")]
    for run_id in [*run_ids, run_ids[0]]:
        outbox = _report(
            project, capsys, "report", "--run-id", run_id, "--summary", f"result {run_id[-1]}"
        )
    notes = download(outbox)
    assert len(notes) == 2
    assert len({metadata["pipeline_run_id"] for metadata, _ in notes}) == 2
    for label in ("result A", "result B"):
        assert sum(label in text for _, text in notes) == 1


def test_nextflow_keeps_early_failures_and_counts_late_retries(tmp_path, delivery, capsys):
    project, download = delivery
    trace = tmp_path / "trace.tsv"
    with trace.open("w", encoding="utf-8") as handle:
        handle.write("name\tstatus\tworkdir\tsubmit\tcomplete\n")
        handle.write("check\tFAILED\t1\t-\t-\n")
        handle.write("retry\tFAILED\t2\t2025-01-02T10:00:00Z\t-\n")
        # Put both failures more than 32 MiB before the final attempt.
        directory = "a/" * 500
        for i in range(34_000):
            handle.write(f"batch ({i})\tCOMPLETED\t{directory}{i}\t-\t-\n")
        handle.write("retry\tCOMPLETED\t3\t-\t2025-01-02T11:00:00Z\n")
    outbox = _report(project, capsys, "nextflow", "--trace", str(trace))
    [(metadata, text)] = download(outbox)
    assert metadata["pipeline_status"] == "error"
    assert int(metadata["pipeline_nextflow_failed_count"]) == 1
    assert int(metadata["pipeline_nextflow_task_count"]) == 34_002
    assert metadata["pipeline_started_at"] == "2025-01-02T10:00:00+00:00"
    assert metadata["pipeline_ended_at"] == "2025-01-02T11:00:00+00:00"
    assert "Failed task `check`" in text
    assert "Retried attempts: 1" in text


def test_zero_hash_limit_records_the_output_without_its_digest(tmp_path, delivery, capsys):
    project, download = delivery
    path = tmp_path / "scores.csv"
    path.write_bytes(b"one score")
    outbox = _report(project, capsys, "report", "--output", str(path), "--hash-max-bytes", "0")
    [(_, body)] = download(outbox)
    assert "scores.csv" in body
    assert hashlib.sha256(path.read_bytes()).hexdigest() not in body


def test_dvc_counts_a_local_intermediate_only_as_an_output(tmp_path, delivery, capsys):
    project, download = delivery
    (tmp_path / "dvc.lock").write_text("""schema: '2.0'
stages:
  first:
    cmd: first
    outs:
    - path: stage.csv
      md5: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  second:
    cmd: second
    deps:
    - path: ./stage.csv
      md5: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    outs:
    - path: output.csv
      md5: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
""")
    outbox = _report(project, capsys, "dvc")
    [(fields, body)] = download(outbox)
    assert "stage.csv" in body and "output.csv" in body
    assert int(fields["pipeline_output_count"]) == 2
    assert int(fields["pipeline_input_count"]) == 0


@pytest.mark.parametrize("source", ["log", "metadata"])
def test_snakemake_reports_only_external_inputs_across_steps(tmp_path, delivery, source):
    project, download = delivery
    log = tmp_path / "2026-09-28T100000.123456.snakemake.log"
    if source == "log":
        log.write_text("""rule prepare:
    input: raw.csv
    output: stage.csv
    jobid: 1
Finished job 1.
rule finish:
    input: ./stage.csv
    output: results.csv
    jobid: 2
Finished job 2.
""")
    else:
        log.write_text("Building DAG of jobs...")
        records = tmp_path / ".snakemake" / "metadata"
        records.mkdir(parents=True)
        for output, dependency in [("stage.csv", "raw.csv"), ("results.csv", "./stage.csv")]:
            name = base64.urlsafe_b64encode(output.encode()).decode()
            (records / name).write_text(
                json.dumps(
                    {
                        "input": [dependency],
                        "endtime": datetime(2026, 9, 29, tzinfo=timezone.utc).timestamp(),
                    }
                )
            )
    result = snakemake.report(str(log), project=project, cwd=tmp_path, drain=False)
    [(metadata, report)] = download(Path(result["outbox"]))
    assert int(metadata["pipeline_input_count"]) == 1
    assert int(metadata["pipeline_output_count"]) == 2
    for filename in ("raw.csv", "stage.csv", "results.csv"):
        assert filename in report
