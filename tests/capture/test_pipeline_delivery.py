"""Check pipeline reporting through the saved note, its download and the retry queue."""

import json
from pathlib import Path

import httpx
import pytest

from lab_tracker_client import watch
from lab_tracker_client.pipeline_capture import (
    PipelineRun,
    capture_pipeline_run,
    report_pipeline_run,
)
from tests.support.capture import download_note, in_process_tracker


@pytest.fixture(autouse=True)
def pipeline_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "config"))
    for key in (
        "WATCH_CONFIG",
        "WATCH_OUTBOX",
        "SESSION_ID",
        "SESSION_CONTEXT",
        "PIPELINE_CAPTURE",
    ):
        monkeypatch.delenv(f"LAB_TRACKER_{key}", raising=False)


@pytest.fixture
def delivery(client, admin_auth_headers):
    def connect():
        return in_process_tracker(client, admin_auth_headers)

    with connect() as tracker:
        project_id = tracker.get_or_create_project(name="Pipeline results").id

        def read():
            [note] = tracker.list_notes(project_id=project_id)
            return note, download_note(client, admin_auth_headers, note).decode()

        yield {"client_factory": connect, "project_id": project_id}, read


@pytest.mark.parametrize(
    ("fields", "visible"),
    [
        ({"label": "Analysis token=demo-secret"}, "Analysis"),
        ({"summary": "Input https://host.example/qc?sig=demo-secret"}, "https://host.example/qc"),
        ({"tags": ["control-group", "password=demo-secret"]}, "control-group"),
        ({"metadata": {"db_password": "demo-secret", "model": "linear-fit"}}, "linear-fit"),
        (
            {"inputs": [{"uri": "https://host.example/raw", "title": "counts?token=demo-secret"}]},
            "counts",
        ),
    ],
    ids=["label", "summary", "tags", "engine-fields", "pointer-title"],
)
def test_reviewer_context_does_not_publish_credentials(delivery, fields, visible):
    options, read = delivery
    run = PipelineRun(engine="generic", run_id="qc-7", status="success", **fields)
    result = report_pipeline_run(run, **options)

    note, body = read()
    assert "qc-7" in body
    rendered = body + json.dumps(note["metadata"])
    assert visible in rendered
    assert "demo-secret" not in rendered
    assert "demo-secret" not in Path(result["event_path"]).read_text(encoding="utf-8")


def test_repeat_report_during_outage_does_not_claim_a_saved_note_is_pending(delivery, capsys):
    options, read = delivery
    run = PipelineRun(run_id="repeat", summary="Completed overnight")
    report_pipeline_run(run, **options)
    original, _ = read()

    def offline():
        raise httpx.ConnectError("unreachable")

    offline_options = {**options, "client_factory": offline}
    replay = report_pipeline_run(run, **offline_options)
    assert replay["action"] == "already_captured"
    assert "sync_error" not in replay
    assert "queued" not in capsys.readouterr().err
    assert read()[0]["note_id"] == original["note_id"]

    pending = report_pipeline_run(PipelineRun(run_id="fresh"), **offline_options)
    assert "unreachable" in pending["sync_error"]
    assert "fresh is queued" in capsys.readouterr().err


def test_unreadable_run_cannot_claim_a_successful_retry(delivery):
    options, read = delivery
    run = PipelineRun(run_id="recover", summary="Recovered output")
    event = report_pipeline_run(run, drain=False, **options)
    path = Path(event["event_path"])
    path.write_bytes(b"{unfinished")

    retry = capture_pipeline_run(run, drain=False, **options)
    assert retry["action"] == "failed"
    assert "lt outbox sync" in retry["error"]
    assert path.read_bytes() == b"{unfinished"
    with options["client_factory"]() as tracker:
        assert watch.sync_outbox_path(tracker, path.parent)["errors"]
    report_pipeline_run(run, **options)
    assert "Recovered output" in read()[1]


def test_draft_failure_can_retry_without_resending_a_delivered_note(
    delivery, client, admin_auth_headers, capsys
):
    options, read = delivery
    run = PipelineRun(run_id="draft-3", summary="Fit results")
    draft_ready = False

    def serve(request):
        if request.url.path.endswith("/analysis-graph-drafts"):
            if not draft_ready:
                return httpx.Response(503, json={"error": {"message": "provider unavailable"}})
            return httpx.Response(201, json={"data": {"change_set_id": "review-3"}})
        return client._transport.handle_request(request)

    def connect():
        return in_process_tracker(client, admin_auth_headers, transport=httpx.MockTransport(serve))

    options.update(client_factory=connect, request_draft=True)
    first = report_pipeline_run(run, **options)
    saved, body = read()
    assert "Fit results" in body
    assert "sync_error" not in first
    assert "provider unavailable" in first["draft_error"]
    assert "draft" in capsys.readouterr().err

    draft_ready = True
    replay = report_pipeline_run(run, **options)
    assert "draft_error" not in replay
    assert read()[0]["note_id"] == saved["note_id"]
    [status] = watch.outbox_status(replay["outbox"])["events"]
    assert status["change_set_id"] == "review-3"


def test_run_ids_with_scrubbed_text_remain_distinct_and_retryable(tmp_path):
    kwargs = {"cwd": tmp_path, "project_id": "p", "drain": False}
    for secret in ("demo-secret-one", "demo-secret-two"):
        run = PipelineRun(run_id=f"batch?token={secret}")
        report = report_pipeline_run(run, **kwargs)
        assert report["action"] == "captured"
        assert "demo-secret" not in json.dumps(report)
        assert "demo-secret" not in Path(report["event_path"]).read_text(encoding="utf-8")
        assert report_pipeline_run(run, **kwargs)["action"] == "already_captured"


def test_a_different_projects_queue_file_cannot_stand_in_for_a_run(delivery):
    options, _ = delivery
    run = PipelineRun(run_id="run-17")
    first = report_pipeline_run(run, project_id="other-project", drain=False)
    second = report_pipeline_run(run, drain=False, **options)
    target = Path(second["event_path"])
    foreign_report = Path(first["event_path"]).read_bytes()
    target.write_bytes(foreign_report)

    replay = capture_pipeline_run(run, **options)
    assert replay["action"] == "failed"
    assert target.read_bytes() == foreign_report
    with options["client_factory"]() as tracker:
        assert tracker.list_notes(project_id=options["project_id"]) == []


@pytest.mark.parametrize("delivered", [False, True], ids=["offline", "saved"])
def test_retry_recognizes_a_run_id_now_known_to_contain_a_secret(
    delivery, monkeypatch, delivered, capsys
):
    options, _ = delivery
    secret = "example-private-value"
    run = PipelineRun(run_id=f"batch-{secret}")
    # Mimic an old client that did not know the value was a credential.
    original = report_pipeline_run(run, drain=delivered, **options)
    path = Path(original["event_path"])
    before = path.read_bytes()
    monkeypatch.setenv("LAB_TRACKER_ACCESS_TOKEN", secret)

    replay = capture_pipeline_run(run, **options)
    assert replay["action"] == ("already_captured" if delivered else "failed")
    if not delivered:
        assert "credential" in replay["error"]
    assert secret not in json.dumps(replay) + capsys.readouterr().err
    assert path.read_bytes() == before
    assert watch.list_event_files(path.parent) == [path]
    with options["client_factory"]() as tracker:
        assert len(tracker.list_notes(project_id=options["project_id"])) == int(delivered)


def test_an_unrelated_pipeline_does_not_upload_old_credentials(delivery, monkeypatch):
    options, read = delivery
    secret = "example-private-value"
    old = report_pipeline_run(PipelineRun(run_id=secret), drain=False, **options)
    path = Path(old["event_path"])
    before = path.read_bytes()
    monkeypatch.setenv("LAB_TRACKER_ACCESS_TOKEN", secret)

    new = report_pipeline_run(PipelineRun(run_id="current?token=demo-secret"), **options)
    assert "sync_error" not in new
    assert secret not in json.dumps(new)
    assert "credential" in new["sync"]["errors"][0]["error"]
    assert secret not in json.dumps(watch.outbox_status(path.parent))
    assert path.read_bytes() == before
    _, body = read()
    assert "current" in body
    assert secret not in body and "demo-secret" not in body


def test_declared_files_and_log_names_do_not_publish_credentials(delivery, tmp_path, monkeypatch):
    options, read = delivery
    secret = "example-private-value"
    monkeypatch.setenv("LAB_TRACKER_ACCESS_TOKEN", secret)
    log = tmp_path / f"quality-{secret}.log"
    log.write_text("QC complete", encoding="utf-8")
    run = PipelineRun(
        run_id="analysis",
        inputs=[log.name, f"https://host.example/{secret}/raw.csv"],
        logs=[log],
    )
    reported = report_pipeline_run(run, **options)
    _, body = read()
    assert "QC complete" in body
    assert "sha256:" in body
    assert "raw.csv" in body
    assert secret not in body
    assert secret not in Path(reported["event_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("field", ["label", "metadata", "tags", "summary", "inputs", "logs"])
def test_a_credential_hold_leaves_the_next_upload_slot_free(delivery, monkeypatch, field):
    options, read = delivery
    secret = "example-private-value"
    log = Path(f"qc-{secret}.log")
    log.write_text("QC results", encoding="utf-8")
    fields = {
        "tags": [secret],
        "metadata": {"experiment": secret},
        "inputs": [{"title": secret, "uri": "https://host.example/qc"}],
        "logs": [log],
    }
    original = PipelineRun(run_id="a", **{field: fields.get(field, secret)})
    old = report_pipeline_run(original, drain=False, **options)
    path = Path(old["event_path"])
    before = path.read_bytes()
    monkeypatch.setenv("LAB_TRACKER_ACCESS_TOKEN", secret)
    report_pipeline_run(PipelineRun(run_id="z-token", summary="safe run"), drain=False, **options)
    with options["client_factory"]() as tracker:
        result = watch.sync_outbox_path(tracker, path.parent, limit=1)
    _, body = read()
    assert "safe run" in body
    assert "credential" in result["errors"][0]["error"]
    assert path.read_bytes() == before
