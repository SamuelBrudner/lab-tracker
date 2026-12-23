"""PostgreSQL notes selected by a target or capture bundle."""

from uuid import UUID, uuid4

import pytest

from lab_tracker.db_models import NoteTargetModel
from lab_tracker.models import EntityType
from tests.support.drafts_providers import FakeDraftClient
from tests.support.project_graph import ProjectRecords

pytestmark = pytest.mark.postgres


def test_postgres_note_filters_match_one_target_and_count_each_note_once(
    postgres_client, postgres_admin_auth_headers
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Targeted notes")
    question = project.question("Which setting changed?")
    sample = project.dataset(question)
    control = project.dataset(project.question("Which setting stayed the same?"))
    metadata = {"backend": "postgresql", "filter_case": "multi-target"}
    sample_target = {"entity_type": "dataset", "entity_id": sample}
    combined = project.create(
        "/notes",
        raw_content="Notes on both datasets",
        metadata=metadata,
        targets=[
            sample_target,
            {"entity_type": "dataset", "entity_id": control},
            {"entity_type": "question", "entity_id": question},
        ],
    )["note_id"]
    single = project.create("/notes", raw_content="Sample only", targets=[sample_target])["note_id"]
    shared = project.create("/notes", raw_content="Same ID across two record types")["note_id"]
    # API-generated IDs cannot be chosen to collide. Seed this legacy case directly.
    target_id = uuid4()
    with postgres_client.app.state.db_session_factory() as session:
        for kind in (EntityType.CLAIM, EntityType.VISUALIZATION):
            session.add(
                NoteTargetModel(note_id=UUID(shared), entity_type=kind, entity_id=target_id)
            )
        session.commit()

    def notes(total, **filters):
        return project.page("/notes", total=total, project_id=project.project_id, **filters)

    for criteria in ({"target_entity_type": "dataset"}, {"target_entity_id": sample}):
        rows = notes(2, **criteria)
        assert [row["note_id"] for row in rows] == [combined, single]
        assert rows[0]["metadata"] == metadata

    for offset in (0, 1, 2):
        page = notes(2, target_entity_type="dataset", limit=1, offset=offset)
        assert [row["note_id"] for row in page] == [combined, single][offset : offset + 1]

    (duplicate_id,) = notes(1, target_entity_id=str(target_id))
    assert duplicate_id["note_id"] == shared
    (match,) = notes(1, target_entity_type="question", target_entity_id=question)
    assert match["note_id"] == combined
    assert notes(0, target_entity_type="dataset", target_entity_id=question) == []
    assert notes(0, target_entity_id=str(uuid4())) == []


def test_postgres_capture_draft_includes_only_notes_from_the_same_bundle(
    postgres_client, postgres_admin_auth_headers
):
    project = ProjectRecords(postgres_client, postgres_admin_auth_headers, "Bundle sources")

    def capture(text, bundle_id):
        return project.create(
            "/notes", raw_content=text, metadata={"capture_bundle_id": bundle_id}
        )["note_id"]

    image = capture("Notebook image", "bundle-pg")
    voice = capture("Voice transcript", "bundle-pg")
    capture("Another capture", "bundle-pg-2")
    project.create("/notes", raw_content="No bundle")
    postgres_client.app.state.graph_draft_client_factory = lambda _: FakeDraftClient()
    response = postgres_client.post(
        f"/notes/{image}/graph-drafts", headers=postgres_admin_auth_headers
    )
    assert response.status_code == 201, response.text
    draft = response.json()["data"]
    assert draft["status"] == "ready", draft
    saved = postgres_client.get(
        f"/graph-drafts/{draft['change_set_id']}", headers=postgres_admin_auth_headers
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["source_note_ids"] == [image, voice]
