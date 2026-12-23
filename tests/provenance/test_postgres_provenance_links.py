"""Session and analysis links offered for review on PostgreSQL."""

from uuid import uuid4

import pytest

from lab_tracker.models import encode_session_link_code
from lab_tracker.photo_codes import DecodedCode, PhotoCodeDecoder
from tests.provenance.helpers import list_links, run_detection
from tests.support.project_graph import ProjectRecords

pytestmark = pytest.mark.postgres


def test_postgres_review_matches_session_ids_and_commit_prefixes(
    postgres_client, postgres_admin_auth_headers
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Capture identifiers")
    question = project.question("Which condition changed?")
    dataset = project.dataset(
        question,
        status="committed",
        commit_manifest={"files": [{"path": "measurements.csv", "checksum": "sha256:sample"}]},
    )
    commit = "9f2c1d4e5a6b7c8d9e0f1a2b3c4d5e6f70819203"
    analysis = project.analysis("fit", [dataset], code_version=commit, status="committed")
    session = project.create("/sessions", session_type="operational")["session_id"]
    watched = project.create(
        "/notes",
        raw_content="Watched file",
        status="staged",
        metadata={"watch_session_id": session},
    )["note_id"]
    run = project.create(
        "/notes", raw_content="Run log", status="staged", metadata={"run_git_commit": commit[:12]}
    )["note_id"]
    project.create(
        "/notes",
        raw_content="Unrelated note",
        status="staged",
        metadata={"capture_host_label": "rig-2"},
    )

    batch = run_detection(postgres_client, postgres_admin_auth_headers, project.project_id)
    assert batch["status"] == "ready", batch
    links = list_links(postgres_client, postgres_admin_auth_headers, project.project_id)
    exact = [link for link in links if link["basis"] == "exact_id_match"]
    assert len(exact) == 2
    assert {
        (link["source"]["entity_id"], link["target"]["entity_type"], link["target"]["entity_id"])
        for link in exact
    } == {(watched, "session", session), (run, "analysis", analysis["analysis_id"])}


def test_postgres_time_match_is_only_proposed_for_a_note_without_session_hints(
    postgres_client, postgres_admin_auth_headers, monkeypatch
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Session hints")
    session = project.create("/sessions", session_type="operational")["session_id"]
    plain = project.create(
        "/notes",
        raw_content="No session hint",
        status="staged",
        metadata={"capture_host_label": "rig-2"},
    )["note_id"]
    project.create(
        "/notes",
        raw_content="Folder capture",
        status="staged",
        metadata={"watch_session_id": session},
    )
    project.create(
        "/notes",
        raw_content="Explicitly linked",
        status="staged",
        targets=[{"entity_type": "session", "entity_id": session}],
    )

    # Only an upload can carry the server's decoded session code. Use a code outside this project.
    label = f"LT-{encode_session_link_code(uuid4())}"
    decoder = PhotoCodeDecoder(reader=lambda _data, _type: [DecodedCode(label, "QRCode")])
    try:
        with monkeypatch.context() as patch:
            patch.setattr(postgres_client.app.state, "photo_code_decoder", decoder, raising=False)
            photo = postgres_client.post(
                "/notes/upload-file",
                data={"project_id": project.project_id},
                files={"file": ("session-qr.png", b"photo", "image/png")},
                headers=postgres_admin_auth_headers,
            )
    finally:
        decoder.close()
    assert photo.status_code == 201, photo.text
    assert photo.json()["data"]["metadata"]["decoded_session_link_code"] == label

    batch = run_detection(postgres_client, postgres_admin_auth_headers, project.project_id)
    assert batch["status"] == "ready", batch
    links = list_links(postgres_client, postgres_admin_auth_headers, project.project_id)
    (inferred,) = [link for link in links if link["basis"] == "time_window_match"]
    assert inferred["source"] == {"entity_type": "note", "entity_id": plain}
    assert inferred["target"] == {"entity_type": "session", "entity_id": session}
