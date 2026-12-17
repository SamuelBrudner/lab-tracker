from __future__ import annotations

import json
import sys

from lab_tracker_client import cli as lt_cli
from tests.support.capture import cli_tracker, download_note


def _clear_hpc_env(monkeypatch) -> None:
    monkeypatch.delenv("LAB_TRACKER_HPC_CONFIG", raising=False)
    monkeypatch.delenv("LAB_TRACKER_HPC_OUTBOX", raising=False)
    monkeypatch.delenv("LAB_TRACKER_HPC_RUN_ID", raising=False)


def test_hpc_cli_submit_runs_command_and_writes_outbox(
    tmp_path,
    monkeypatch,
    capsys,
) -> None:
    _clear_hpc_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / ".lab-tracker" / "hpc.json"
    lt_cli.main(
        [
            "hpc",
            "init",
            "--project",
            "project-1",
            "--cluster",
            "bouchet",
            "--config",
            str(config_path),
        ]
    )
    capsys.readouterr()

    lt_cli.main(
        [
            "hpc",
            "submit",
            "--config",
            str(config_path),
            "--",
            sys.executable,
            "-c",
            "print('Submitted batch job 12345')",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    event_files = list((tmp_path / ".lab-tracker" / "outbox" / "hpc").glob("*.json"))
    event = json.loads(event_files[0].read_text(encoding="utf-8"))
    assert payload["command"] == "hpc-submit"
    assert payload["job_id"] == "12345"
    assert payload["exit_code"] == 0
    assert len(event_files) == 1
    assert event["event_type"] == "submit"
    assert event["scheduler"]["job_id"] == "12345"


def test_hpc_finish_syncs_the_run_metric_once(
    tmp_path, monkeypatch, capsys, client, admin_auth_headers
) -> None:
    _clear_hpc_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    config = str(tmp_path / ".lab-tracker" / "hpc.json")

    def hpc(command, *args):
        lt_cli.main(["hpc", command, "--config", config, *args])
        return json.loads(capsys.readouterr().out)

    with cli_tracker(client, admin_auth_headers, monkeypatch) as tracker:
        project = tracker.get_or_create_project(name="Cluster runs").id
        hpc("init", "--project", project, "--cluster", "generic")
        assert hpc("begin", "--run", "run-1")["event_type"] == "begin"
        finish = hpc("finish", "--run", "run-1", "--exit-code", "0", "--metric", "accuracy=0.9")
        assert finish["event_type"] == "finish"
        status = hpc("status")
        assert status["pending"] == status["total"] == 2
        for _ in range(2):
            assert hpc("sync")["errors"] == []
        notes = tracker.list_notes(project_id=project)

    assert len(notes) == 2
    events = {n["metadata"]["hpc_event_type"]: n for n in notes}
    assert events.keys() == {"begin", "finish"}
    assert all(n["metadata"]["hpc_run_id"] == "run-1" for n in notes)
    report = download_note(client, admin_auth_headers, events["finish"])
    assert any(line.endswith(b"accuracy: 0.9") for line in report.splitlines())
