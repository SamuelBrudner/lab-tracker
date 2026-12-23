from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from lab_tracker.errors import ValidationError
from lab_tracker.models import (
    EntityRef,
    EntityType,
    ExplorationNode,
    ExplorationNodeType,
    GraphChangeSet,
    GraphDraftMode,
    Note,
)
from lab_tracker.services.graph_draft_context import (
    CONTEXT_FIELD_CHAR_LIMIT,
    CUE_TERM_LIMIT,
    GraphContextBuilder,
    _capped_text,
    _compact_note,
    _cue_terms,
    _entity_label,
    _graph_batch_context_summary,
    _source_artifact_packet,
    entity_id,
)
from lab_tracker.services.shared import MEETING_NOTE_TYPE, NOTE_TYPE_METADATA_KEY, is_meeting_note
from tests.graph_drafts.record_helpers import make_change_set, stub_builder
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


def test_graph_context_builder_image_only_packet_includes_summary() -> None:
    note = Note(
        note_id=uuid4(),
        project_id=uuid4(),
        raw_content="Whiteboard sketch",
    )
    builder = GraphContextBuilder(
        projects=SimpleNamespace(),
        questions=SimpleNamespace(),
        notes=SimpleNamespace(),
        sessions=SimpleNamespace(),
        datasets=SimpleNamespace(),
        analyses=SimpleNamespace(),
        claims=SimpleNamespace(),
        visualizations=SimpleNamespace(),
    )

    packet = builder.image_only_context_packet(
        note,
        source_notes=[note],
        user_hint="focus on controls",
    )

    assert packet["mode"] == GraphDraftMode.IMAGE_ONLY.value
    assert packet["source_artifacts"][0]["type"] == "text"
    assert packet["context_summary"]["counts"]["source_artifacts"] == 1
    assert packet["context_summary"]["counts"]["cue_matched"] == 0
    assert packet["context_summary"]["counts"]["exploration_nodes"] == 0
    assert packet["context_summary"]["slot_fill"] == {
        "active_floor": 0,
        "staged_fill": 0,
        "cue_match": 0,
        "recent": 0,
        "alias_match": 0,
    }
    assert packet["context_summary"]["cue_terms"] == []
    assert "Image-only draft" in packet["warning"]


def test_batch_context_without_exploration_still_includes_the_source_note() -> None:
    api = repository_backed_api()
    actor = make_actor()
    project = api.create_project("Exploration disabled", actor=actor)
    note = api.create_note(project_id=project.project_id, raw_content="First run", actor=actor)
    builder = GraphContextBuilder(
        projects=api.projects,
        questions=api.questions,
        notes=api.notes,
        sessions=api.sessions,
        datasets=api.datasets,
        analyses=api.analyses,
        claims=api.claims,
        visualizations=api.visualizations,
        exploration=None,
    )

    packet = builder.build_batch_graph_context([note], actor=actor)

    (block,) = packet["projects"]
    assert block["note_ids_in_batch"] == [str(note.note_id)]
    assert block["exploration_nodes"] == []
    assert packet["context_summary"]["counts"]["exploration_nodes"] == 0


def test_cue_terms_are_rare_first_stopword_free_and_bounded() -> None:
    texts = [
        "Rig 2 fly 12 kynurenine assay",
        "the assay with plate 3",
        "kynurenine assay repeat",
    ]

    # Document frequency ascending, then longest token, then alphabetical.
    # 'the'/'with' are stopwords, 'rig'/'fly' are below the minimum length,
    # and '2'/'12'/'3' are all-digit tokens.
    assert _cue_terms(texts) == ["repeat", "plate", "kynurenine", "assay"]
    assert _cue_terms(texts) == _cue_terms(texts)

    many_tokens = " ".join(f"token{index:02d}" for index in range(30))
    assert len(_cue_terms([many_tokens])) == CUE_TERM_LIMIT
    assert _cue_terms(["the and with 12 rig"]) == []


def test_capped_text_caps_at_context_field_limit() -> None:
    assert _capped_text("x" * 300) == "x" * CONTEXT_FIELD_CHAR_LIMIT
    assert len(_capped_text("x" * 300) or "") == 240
    assert _capped_text(None) is None
    assert _capped_text("") is None


def _meeting_note() -> Note:
    return Note(
        note_id=uuid4(),
        project_id=uuid4(),
        raw_content="Lab meeting: discussed PV inhibition follow-ups",
        metadata={NOTE_TYPE_METADATA_KEY: MEETING_NOTE_TYPE},
    )


def _plain_note() -> Note:
    return Note(
        note_id=uuid4(),
        project_id=uuid4(),
        raw_content="Bench note",
        metadata={"capture_source": "mobile"},
    )


def test_is_meeting_note_keys_off_metadata_note_type() -> None:
    assert is_meeting_note(_meeting_note()) is True
    assert is_meeting_note(_plain_note()) is False
    # A different note_type value is not a meeting.
    other = Note(
        note_id=uuid4(),
        project_id=uuid4(),
        raw_content="x",
        metadata={"note_type": "memo"},
    )
    assert is_meeting_note(other) is False


def test_compact_note_and_source_artifact_expose_is_meeting() -> None:
    meeting = _meeting_note()
    plain = _plain_note()
    assert _compact_note(meeting)["is_meeting"] is True
    assert _compact_note(plain)["is_meeting"] is False
    assert _source_artifact_packet(meeting)["is_meeting"] is True
    assert _source_artifact_packet(plain)["is_meeting"] is False


def test_graph_batch_context_summary_counts_meeting_notes() -> None:
    packet = {
        "batch_notes": [
            {"id": "a", "is_meeting": True},
            {"id": "b", "is_meeting": False},
            {"id": "c", "is_meeting": True},
        ],
        "source_artifacts": [],
        "projects": [],
        "truncated_note_count": 0,
    }
    summary = _graph_batch_context_summary(packet)
    assert summary["counts"]["meeting_notes"] == 2
    assert summary["counts"]["batch_notes"] == 3


def test_graph_change_set_meeting_note_count_reads_context_packet() -> None:
    with_meetings = GraphChangeSet(
        change_set_id=uuid4(),
        project_id=uuid4(),
        source_note_id=uuid4(),
        model="fake-gpt",
        prompt_version="test",
        context_packet={"context_summary": {"counts": {"meeting_notes": 3}}},
    )
    assert with_meetings.meeting_note_count == 3

    # Note-scoped drafts (no batch summary) and malformed packets count as zero.
    assert make_change_set(uuid4()).meeting_note_count == 0
    malformed = GraphChangeSet(
        change_set_id=uuid4(),
        project_id=uuid4(),
        source_note_id=uuid4(),
        model="fake-gpt",
        prompt_version="test",
        context_packet={"context_summary": {"counts": {"meeting_notes": True}}},
    )
    assert malformed.meeting_note_count == 0


def _exploration_node(project_id: UUID) -> ExplorationNode:
    return ExplorationNode(
        node_id=uuid4(),
        project_id=project_id,
        node_type=ExplorationNodeType.DEAD_END,
        title="Bootstrap path underpowered",
        target=EntityRef(entity_type=EntityType.QUESTION, entity_id=uuid4()),
        hypothesis="h",
        failure_mode="f",
        lesson="l",
    )


def test_graph_context_builder_resolves_exploration_nodes() -> None:
    node = _exploration_node(uuid4())
    builder = stub_builder(
        exploration=SimpleNamespace(get_exploration_node=lambda node_id: node),
    )

    resolved = builder.get_graph_entity(EntityType.EXPLORATION_NODE, node.node_id)

    assert resolved is node
    assert entity_id(EntityType.EXPLORATION_NODE, node) == node.node_id
    assert _entity_label(EntityType.EXPLORATION_NODE, node) == node.title


def test_graph_context_builder_without_exploration_service_rejects_exploration_refs() -> None:
    builder = stub_builder(exploration=None)

    with pytest.raises(ValidationError, match="Unsupported entity type."):
        builder.get_graph_entity(EntityType.EXPLORATION_NODE, uuid4())
