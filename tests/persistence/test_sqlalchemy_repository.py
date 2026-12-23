from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event

from lab_tracker.db_models import DatasetFileModel, DatasetModel, UserModel
from lab_tracker.member_onboarding import ALIGNMENT_MODE_KEY
from lab_tracker.models import (
    AcquisitionOutput,
    Analysis,
    AnalysisStatus,
    Claim,
    ClaimEdge,
    ClaimRelation,
    ClaimStatus,
    Dataset,
    DatasetCommitManifest,
    DatasetFile,
    DatasetStatus,
    EntityRef,
    EntityType,
    EntityVersion,
    ExternalArtifactReference,
    GraphChangeSet,
    GraphChangeSetStatus,
    GroupMembership,
    Note,
    NoteStatus,
    OutcomeStatus,
    Project,
    ProjectGroup,
    ProjectGroupKind,
    ProjectMembershipRole,
    ProjectStatus,
    Question,
    QuestionLink,
    QuestionLinkRole,
    QuestionStatus,
    QuestionType,
    Session,
    SessionStatus,
    SessionType,
    SupervisionEdge,
    Visualization,
)
from lab_tracker.sqlalchemy_repository import SQLAlchemyLabTrackerRepository


def _ts(offset_seconds: int = 0) -> datetime:
    return datetime(2026, 2, 7, tzinfo=timezone.utc) + timedelta(seconds=offset_seconds)


def _add_user(db_session, user_id, username: str) -> None:  # noqa: ANN001
    db_session.add(
        UserModel(
            user_id=str(user_id),
            username=username,
            password_hash="unused",
            role="viewer",
        )
    )
    db_session.flush()


def test_alignment_rejects_a_stale_checkpoint_timestamp(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(project_id=uuid4(), name="Checkpoint")
    repo.projects.save(project)
    db_session.flush()
    checkpoint = Note(
        note_id=uuid4(), project_id=project.project_id, raw_content="Initial", updated_at=_ts()
    )
    repo.notes.save(checkpoint)
    proposal = checkpoint.model_copy(
        update={"metadata": {ALIGNMENT_MODE_KEY: "manual"}, "updated_at": _ts(2)}
    )
    checkpoint.metadata["concurrent"] = "keep"
    checkpoint.updated_at = _ts(1)
    repo.notes.save(checkpoint)
    finalize = repo.notes.try_finalize_member_onboarding_alignment
    assert finalize(proposal, expected_updated_at=_ts()) is None
    assert repo.notes.get(checkpoint.note_id).metadata == {"concurrent": "keep"}
    result = finalize(proposal, expected_updated_at=_ts(1))
    assert result.metadata == {"concurrent": "keep", ALIGNMENT_MODE_KEY: "manual"}


def test_project_repository_crud(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Persistence",
        description="Scaffold SQL repository",
        status=ProjectStatus.ACTIVE,
        created_by="operator-1",
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    repo.commit()
    assert repo.projects.get(project.project_id) == project
    assert repo.projects.list() == [project]
    project = project.model_copy(update={"description": "Revised", "updated_at": _ts(1)})
    repo.projects.save(project)
    repo.commit()
    db_session.expire_all()
    assert repo.projects.get(project.project_id) == project
    deleted = repo.projects.delete(project.project_id)
    repo.commit()
    assert deleted == project
    assert repo.projects.get(project.project_id) is None


def test_project_group_repository_crud_and_membership_queries(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    user_id = uuid4()
    _add_user(db_session, user_id, "pi-user")
    group = ProjectGroup(
        group_id=uuid4(),
        name="Neural systems lab",
        description="PI portfolio container",
        kind=ProjectGroupKind.LAB,
        group_read_all=True,
        created_by="operator-1",
        created_at=_ts(),
        updated_at=_ts(),
    )
    project = Project(
        project_id=uuid4(),
        group_id=group.group_id,
        name="Grouped project",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    membership = GroupMembership(
        membership_id=uuid4(),
        group_id=group.group_id,
        user_id=user_id,
        role=ProjectMembershipRole.OWNER,
        created_by="operator-1",
        created_at=_ts(2),
        updated_at=_ts(2),
    )

    repo.project_groups.save(group)
    db_session.flush()
    repo.projects.save(project)
    db_session.flush()
    repo.group_memberships.save(membership)
    repo.commit()

    expected_membership = membership.model_copy(
        update={"username": "pi-user", "user_global_role": "viewer"}
    )
    assert repo.project_groups.get(group.group_id) == group
    assert repo.projects.get(project.project_id) == project
    assert repo.group_memberships.get(membership.membership_id) == expected_membership
    assert repo.get_group_membership(group_id=group.group_id, user_id=user_id) == (
        expected_membership
    )
    assert repo.query_project_groups(kind=ProjectGroupKind.LAB.value) == ([group], 1)
    assert repo.query_projects(group_id=group.group_id) == ([project], 1)
    assert repo.query_group_memberships(group_id=group.group_id) == ([expected_membership], 1)
    assert repo.query_group_memberships(user_id=user_id) == ([expected_membership], 1)

    updated = group.model_copy(update={"name": "Renamed lab", "group_read_all": False})
    repo.project_groups.save(updated)
    repo.commit()

    # updated_at is managed DB-side via onupdate; adopt the persisted value.
    reloaded = repo.project_groups.get(group.group_id)
    expected = updated.model_copy(update={"updated_at": reloaded.updated_at})
    assert reloaded == expected
    assert repo.project_groups.delete(group.group_id) == expected
    repo.commit()
    assert repo.project_groups.get(group.group_id) is None


def test_supervision_edge_repository_queries_active_and_as_of_edges(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    supervisor_user_id = uuid4()
    successor_user_id = uuid4()
    supervisee_user_id = uuid4()
    _add_user(db_session, supervisor_user_id, "primary-supervisor")
    _add_user(db_session, successor_user_id, "successor-supervisor")
    _add_user(db_session, supervisee_user_id, "supervisee")
    historical_edge = SupervisionEdge(
        edge_id=uuid4(),
        supervisor_user_id=supervisor_user_id,
        supervisee_user_id=supervisee_user_id,
        started_at=_ts(1),
        ended_at=_ts(20),
        created_at=_ts(1),
        updated_at=_ts(20),
    )
    active_edge = SupervisionEdge(
        edge_id=uuid4(),
        supervisor_user_id=successor_user_id,
        supervisee_user_id=supervisee_user_id,
        started_at=_ts(20),
        created_at=_ts(20),
        updated_at=_ts(20),
    )

    repo.supervision_edges.save(historical_edge)
    repo.supervision_edges.save(active_edge)
    repo.commit()

    active_edges, active_total = repo.query_supervision_edges(
        supervisee_user_id=supervisee_user_id,
        active_only=True,
    )
    historical_edges, historical_total = repo.query_supervision_edges(
        supervisee_user_id=supervisee_user_id,
        as_of=_ts(10),
    )

    assert repo.supervision_edges.get(historical_edge.edge_id) == historical_edge
    assert active_total == 1
    assert active_edges == [active_edge]
    assert historical_total == 1
    assert historical_edges == [historical_edge]
    assert repo.supervision_edges.delete(active_edge.edge_id) == active_edge
    repo.commit()
    assert repo.supervision_edges.get(active_edge.edge_id) is None


def test_supervision_edge_repository_filters_by_a_set_of_supervisees(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    supervisor_user_id = uuid4()
    first_supervisee = uuid4()
    second_supervisee = uuid4()
    other_supervisee = uuid4()
    _add_user(db_session, supervisor_user_id, "set-supervisor")
    edges = []
    for index, supervisee_user_id in enumerate(
        (first_supervisee, second_supervisee, other_supervisee)
    ):
        _add_user(db_session, supervisee_user_id, f"set-supervisee-{index}")
        edge = SupervisionEdge(
            edge_id=uuid4(),
            supervisor_user_id=supervisor_user_id,
            supervisee_user_id=supervisee_user_id,
            started_at=_ts(index + 1),
            created_at=_ts(index + 1),
            updated_at=_ts(index + 1),
        )
        repo.supervision_edges.save(edge)
        edges.append(edge)
    repo.commit()

    selected, total = repo.query_supervision_edges(
        supervisee_user_ids={first_supervisee, second_supervisee},
    )
    none_selected, none_total = repo.query_supervision_edges(supervisee_user_ids=set())

    assert selected == edges[:2]
    assert total == 2
    assert none_selected == []
    assert none_total == 0


def test_question_repository_persists_parent_links(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Question Graph",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    parent_question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Primary hypothesis?",
        question_type=QuestionType.HYPOTHESIS_DRIVEN,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[],
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    child_question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Follow-up measure?",
        question_type=QuestionType.METHOD_DEV,
        status=QuestionStatus.STAGED,
        parent_question_ids=[parent_question.question_id],
        created_at=_ts(2),
        updated_at=_ts(2),
    )
    repo.questions.save(parent_question)
    repo.questions.save(child_question)
    repo.commit()
    loaded_child = repo.questions.get(child_question.question_id)
    assert loaded_child is not None
    assert loaded_child.parent_question_ids == [parent_question.question_id]


def test_note_repository_persists_supported_children(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Notes",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    db_session.flush()
    note = Note(
        note_id=uuid4(),
        project_id=project.project_id,
        raw_content="capture.md",
        transcribed_text="signal stable",
        targets=[EntityRef(entity_type=EntityType.PROJECT, entity_id=project.project_id)],
        metadata={"ignored": "schema-gap"},
        status=NoteStatus.COMMITTED,
        created_at=_ts(3),
        updated_at=_ts(3),
    )
    repo.notes.save(note)
    repo.commit()
    loaded_note = repo.notes.get(note.note_id)
    assert loaded_note is not None
    assert loaded_note.targets == note.targets
    assert loaded_note.metadata == {"ignored": "schema-gap"}
    assert loaded_note.raw_asset is None


def test_dataset_repository_preserves_commit_manifest(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Datasets",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Does the manifest survive persistence?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[],
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    dataset = Dataset(
        dataset_id=uuid4(),
        project_id=project.project_id,
        commit_hash="commit-1",
        primary_question_id=question.question_id,
        question_links=[
            QuestionLink(
                question_id=question.question_id,
                role=QuestionLinkRole.PRIMARY,
                outcome_status=OutcomeStatus.SUPPORTS,
            )
        ],
        commit_manifest=DatasetCommitManifest(
            files=[
                DatasetFile(
                    path="raw/data.csv",
                    checksum="sha256:dataset-file",
                    size_bytes=12,
                )
            ],
            metadata={"run": "7"},
            nwb_metadata={"Session Description": "baseline"},
            bids_metadata={"Name": "Example"},
            note_ids=[uuid4()],
            question_links=[
                QuestionLink(
                    question_id=question.question_id,
                    role=QuestionLinkRole.PRIMARY,
                    outcome_status=OutcomeStatus.SUPPORTS,
                )
            ],
            source_session_id=uuid4(),
        ),
        status=DatasetStatus.COMMITTED,
        created_at=_ts(2),
        updated_at=_ts(2),
    )

    repo.projects.save(project)
    repo.questions.save(question)
    repo.datasets.save(dataset)
    repo.commit()

    loaded_dataset = repo.datasets.get(dataset.dataset_id)
    assert loaded_dataset is not None
    assert loaded_dataset.commit_manifest.files == dataset.commit_manifest.files
    assert loaded_dataset.commit_manifest.metadata == {"run": "7"}
    assert loaded_dataset.commit_manifest.nwb_metadata == {"Session Description": "baseline"}
    assert loaded_dataset.commit_manifest.bids_metadata == {"Name": "Example"}
    assert loaded_dataset.commit_manifest.note_ids == dataset.commit_manifest.note_ids
    assert (
        loaded_dataset.commit_manifest.source_session_id
        == dataset.commit_manifest.source_session_id
    )
    stored_dataset = db_session.get(DatasetModel, dataset.dataset_id)
    assert stored_dataset is not None
    assert stored_dataset.manifest_files[0]["size_bytes"] == 12


def test_dataset_repository_reads_legacy_manifest_file_without_size(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Legacy dataset",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Does a legacy manifest remain readable?",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[],
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    dataset = Dataset(
        dataset_id=uuid4(),
        project_id=project.project_id,
        commit_hash="legacy-commit",
        primary_question_id=question.question_id,
        question_links=[
            QuestionLink(
                question_id=question.question_id,
                role=QuestionLinkRole.PRIMARY,
                outcome_status=OutcomeStatus.SUPPORTS,
            )
        ],
        commit_manifest=DatasetCommitManifest(
            files=[],
            question_links=[
                QuestionLink(
                    question_id=question.question_id,
                    role=QuestionLinkRole.PRIMARY,
                    outcome_status=OutcomeStatus.SUPPORTS,
                )
            ],
        ),
        status=DatasetStatus.COMMITTED,
        created_at=_ts(2),
        updated_at=_ts(2),
    )

    repo.projects.save(project)
    repo.questions.save(question)
    repo.datasets.save(dataset)
    repo.commit()
    row = db_session.get(DatasetModel, dataset.dataset_id)
    assert row is not None
    row.manifest_files = [{"path": "legacy/data.csv", "checksum": "sha256:legacy"}]
    db_session.commit()
    db_session.expire_all()

    loaded = repo.datasets.get(dataset.dataset_id)

    assert loaded is not None
    assert loaded.commit_hash == "legacy-commit"
    assert loaded.commit_manifest.files == [
        DatasetFile(
            path="legacy/data.csv",
            checksum="sha256:legacy",
            size_bytes=None,
        )
    ]


def test_acquisition_output_repository_crud(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Sessions",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    session = Session(
        session_id=uuid4(),
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    output = AcquisitionOutput(
        output_id=uuid4(),
        session_id=session.session_id,
        file_path="rig/output.bin",
        checksum="abc123",
        size_bytes=42,
        created_at=_ts(2),
        updated_at=_ts(2),
    )

    repo.projects.save(project)
    db_session.flush()
    repo.sessions.save(session)
    db_session.flush()
    repo.acquisition_outputs.save(output)
    repo.commit()

    assert repo.acquisition_outputs.get(output.output_id) == output
    assert repo.acquisition_outputs.list() == [output]

    deleted = repo.acquisition_outputs.delete(output.output_id)
    repo.commit()
    assert deleted == output
    assert repo.acquisition_outputs.get(output.output_id) is None


def test_query_questions_applies_filters_and_pagination(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    owner_user_id = uuid4()
    other_user_id = uuid4()
    _add_user(db_session, owner_user_id, "question-owner")
    _add_user(db_session, other_user_id, "question-other")
    project = Project(
        project_id=uuid4(),
        name="Filtered questions",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    db_session.flush()

    active_ids = []
    for index in range(3):
        question = Question(
            question_id=uuid4(),
            project_id=project.project_id,
            text=f"Question {index}",
            question_type=QuestionType.DESCRIPTIVE,
            status=QuestionStatus.ACTIVE if index < 2 else QuestionStatus.STAGED,
            created_by=str(other_user_id) if index == 2 else f"legacy-question-{index}",
            created_by_user_id=other_user_id if index == 1 else owner_user_id,
            parent_question_ids=[],
            created_at=_ts(index + 1),
            updated_at=_ts(index + 1),
        )
        repo.questions.save(question)
        if question.status == QuestionStatus.ACTIVE:
            active_ids.append(question.question_id)
    repo.commit()

    page, total = repo.query_questions(
        project_id=project.project_id,
        status=QuestionStatus.ACTIVE.value,
        limit=1,
        offset=1,
    )

    assert total == 2
    assert len(page) == 1
    assert page[0].question_id == active_ids[1]

    created_page, created_total = repo.query_questions(
        project_id=project.project_id,
        created_by=str(other_user_id),
    )

    assert created_total == 1
    assert [item.question_id for item in created_page] == [active_ids[1]]


def test_query_questions_applies_substring_search_in_database(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Question search",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    repo.questions.save(
        Question(
            question_id=uuid4(),
            project_id=project.project_id,
            text="What is the baseline distribution?",
            hypothesis="Baseline differs by condition",
            question_type=QuestionType.DESCRIPTIVE,
            status=QuestionStatus.ACTIVE,
            parent_question_ids=[],
            created_at=_ts(1),
            updated_at=_ts(1),
        )
    )
    repo.questions.save(
        Question(
            question_id=uuid4(),
            project_id=project.project_id,
            text="Signal drift check",
            hypothesis=None,
            question_type=QuestionType.DESCRIPTIVE,
            status=QuestionStatus.ACTIVE,
            parent_question_ids=[],
            created_at=_ts(2),
            updated_at=_ts(2),
        )
    )
    repo.commit()

    page, total = repo.query_questions(project_id=project.project_id, search="baseline")

    assert total == 1
    assert [question.text for question in page] == ["What is the baseline distribution?"]


def test_query_question_and_note_ids_filter_before_pagination(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Goal-linked pagination",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)

    questions = [
        Question(
            question_id=uuid4(),
            project_id=project.project_id,
            text=f"Ordered question {index}",
            question_type=QuestionType.DESCRIPTIVE,
            status=QuestionStatus.ACTIVE,
            created_at=_ts(index + 1),
            updated_at=_ts(index + 1),
        )
        for index in range(3)
    ]
    notes = [
        Note(
            note_id=uuid4(),
            project_id=project.project_id,
            raw_content=f"Ordered note {index}",
            status=NoteStatus.COMMITTED,
            created_at=_ts(index + 4),
            updated_at=_ts(index + 4),
        )
        for index in range(3)
    ]
    for question in questions:
        repo.questions.save(question)
    for note in notes:
        repo.notes.save(note)
    repo.commit()

    question_page, question_total = repo.query_questions(
        project_id=project.project_id,
        question_ids={questions[0].question_id, questions[2].question_id},
        search="ordered",
        limit=1,
        offset=1,
    )
    note_page, note_total = repo.query_notes(
        project_id=project.project_id,
        note_ids={notes[0].note_id, notes[2].note_id},
        search="ordered",
        limit=1,
        offset=1,
    )

    assert question_total == 2
    assert [item.question_id for item in question_page] == [questions[2].question_id]
    assert note_total == 2
    assert [item.note_id for item in note_page] == [notes[2].note_id]
    assert repo.query_questions(question_ids=set(), limit=1, offset=0) == ([], 0)
    assert repo.query_notes(note_ids=set(), limit=1, offset=0) == ([], 0)


def test_note_repository_list_batches_child_queries(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Batch notes",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    db_session.flush()
    expected = {}

    def add_notes(start, stop):
        for index in range(start, stop):
            targets = (
                [EntityRef(entity_type=EntityType.DATASET, entity_id=uuid4())] if index % 3 else []
            )
            note_id = uuid4()
            expected[note_id] = targets
            repo.notes.save(
                Note(
                    note_id=note_id,
                    project_id=project.project_id,
                    raw_content=f"note {index}",
                    targets=targets,
                    status=NoteStatus.STAGED,
                    created_at=_ts(index + 1),
                    updated_at=_ts(index + 1),
                )
            )
        repo.commit()

    def read_page():
        reads = 0

        def count_reads(_conn, _cursor, statement, *_args):
            nonlocal reads
            if statement.lstrip().upper().startswith("SELECT"):
                reads += 1

        engine = db_session.get_bind()
        event.listen(engine, "before_cursor_execute", count_reads)
        try:
            notes = repo.notes.list()
        finally:
            event.remove(engine, "before_cursor_execute", count_reads)
        assert len(notes) == len(expected)
        assert {note.note_id: note.targets for note in notes} == expected
        return reads

    add_notes(0, 3)
    small_page_reads = read_page()
    add_notes(3, 30)
    assert read_page() <= small_page_reads


def test_query_notes_filters_by_target(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    owner_user_id = uuid4()
    other_user_id = uuid4()
    _add_user(db_session, owner_user_id, "note-owner")
    _add_user(db_session, other_user_id, "note-other")
    project = Project(
        project_id=uuid4(),
        name="Note targets",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    dataset_target = uuid4()
    extra_dataset_target = uuid4()
    other_target = uuid4()
    repo.projects.save(project)
    db_session.flush()
    repo.notes.save(
        Note(
            note_id=uuid4(),
            project_id=project.project_id,
            raw_content="dataset note",
            targets=[
                EntityRef(entity_type=EntityType.DATASET, entity_id=dataset_target),
                EntityRef(entity_type=EntityType.DATASET, entity_id=extra_dataset_target),
            ],
            status=NoteStatus.STAGED,
            created_by=str(other_user_id),
            created_by_user_id=owner_user_id,
            created_at=_ts(1),
            updated_at=_ts(1),
        )
    )
    repo.notes.save(
        Note(
            note_id=uuid4(),
            project_id=project.project_id,
            raw_content="other note",
            targets=[EntityRef(entity_type=EntityType.DATASET, entity_id=other_target)],
            status=NoteStatus.STAGED,
            created_by="legacy-note-other",
            created_by_user_id=other_user_id,
            created_at=_ts(2),
            updated_at=_ts(2),
        )
    )
    repo.commit()

    notes, total = repo.query_notes(
        project_id=project.project_id,
        target_entity_type=EntityType.DATASET.value,
        target_entity_id=dataset_target,
        limit=None,
        offset=0,
    )

    assert total == 1
    assert [note.raw_content for note in notes] == ["dataset note"]

    target_type_notes, target_type_total = repo.query_notes(
        project_id=project.project_id,
        target_entity_type=EntityType.DATASET.value,
        limit=None,
        offset=0,
    )

    assert target_type_total == 2
    assert [note.raw_content for note in target_type_notes] == ["dataset note", "other note"]

    target_id_notes, target_id_total = repo.query_notes(
        project_id=project.project_id,
        target_entity_id=extra_dataset_target,
        limit=None,
        offset=0,
    )

    assert target_id_total == 1
    assert [note.raw_content for note in target_id_notes] == ["dataset note"]

    created_notes, created_total = repo.query_notes(
        project_id=project.project_id,
        created_by=str(other_user_id),
    )

    assert created_total == 1
    assert [note.raw_content for note in created_notes] == ["other note"]


def test_query_notes_applies_substring_search_in_database(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Note search",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    repo.projects.save(project)
    db_session.flush()
    repo.notes.save(
        Note(
            note_id=uuid4(),
            project_id=project.project_id,
            raw_content="raw baseline capture",
            transcribed_text=None,
            status=NoteStatus.STAGED,
            created_at=_ts(1),
            updated_at=_ts(1),
        )
    )
    repo.notes.save(
        Note(
            note_id=uuid4(),
            project_id=project.project_id,
            raw_content="raw capture",
            transcribed_text="Follow-up baseline summary",
            status=NoteStatus.STAGED,
            created_at=_ts(2),
            updated_at=_ts(2),
        )
    )
    repo.commit()

    notes, total = repo.query_notes(project_id=project.project_id, search="baseline")

    assert total == 2
    assert [note.raw_content for note in notes] == ["raw baseline capture", "raw capture"]


def test_query_sessions_and_acquisition_outputs_apply_filters_and_pagination(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Session filters",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Session anchor",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[],
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    active_session = Session(
        session_id=uuid4(),
        project_id=project.project_id,
        session_type=SessionType.SCIENTIFIC,
        status=SessionStatus.ACTIVE,
        primary_question_id=question.question_id,
        started_at=_ts(2),
        created_at=_ts(2),
        updated_at=_ts(2),
    )
    closed_session = Session(
        session_id=uuid4(),
        project_id=project.project_id,
        session_type=SessionType.OPERATIONAL,
        status=SessionStatus.CLOSED,
        started_at=_ts(3),
        created_at=_ts(3),
        updated_at=_ts(3),
    )

    repo.projects.save(project)
    db_session.flush()
    repo.questions.save(question)
    db_session.flush()
    repo.sessions.save(active_session)
    repo.sessions.save(closed_session)
    db_session.flush()
    repo.acquisition_outputs.save(
        AcquisitionOutput(
            output_id=uuid4(),
            session_id=active_session.session_id,
            file_path="capture/alpha.bin",
            checksum="checksum-1",
            size_bytes=10,
            created_at=_ts(4),
            updated_at=_ts(4),
        )
    )
    repo.acquisition_outputs.save(
        AcquisitionOutput(
            output_id=uuid4(),
            session_id=active_session.session_id,
            file_path="capture/beta.bin",
            checksum="checksum-2",
            size_bytes=12,
            created_at=_ts(5),
            updated_at=_ts(5),
        )
    )
    repo.acquisition_outputs.save(
        AcquisitionOutput(
            output_id=uuid4(),
            session_id=closed_session.session_id,
            file_path="capture/other.bin",
            checksum="checksum-3",
            size_bytes=14,
            created_at=_ts(6),
            updated_at=_ts(6),
        )
    )
    repo.commit()

    sessions, total_sessions = repo.query_sessions(
        project_id=project.project_id,
        status=SessionStatus.ACTIVE.value,
        limit=1,
        offset=0,
    )
    outputs, total_outputs = repo.query_acquisition_outputs(
        session_id=active_session.session_id,
        limit=1,
        offset=1,
    )

    assert total_sessions == 1
    assert [item.session_id for item in sessions] == [active_session.session_id]
    assert total_outputs == 2
    assert [item.file_path for item in outputs] == ["capture/beta.bin"]


def test_query_datasets_dataset_files_and_note_targets_use_focused_repository_paths(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    owner_user_id = uuid4()
    other_user_id = uuid4()
    _add_user(db_session, owner_user_id, "dataset-owner")
    _add_user(db_session, other_user_id, "dataset-other")
    project = Project(
        project_id=uuid4(),
        name="Dataset focus",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Dataset anchor",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[],
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    staged_dataset = Dataset(
        dataset_id=uuid4(),
        project_id=project.project_id,
        commit_hash="dataset-commit-1",
        primary_question_id=question.question_id,
        question_links=[
            QuestionLink(
                question_id=question.question_id,
                role=QuestionLinkRole.PRIMARY,
                outcome_status=OutcomeStatus.SUPPORTS,
            )
        ],
        commit_manifest=DatasetCommitManifest(
            files=[],
            question_links=[
                QuestionLink(
                    question_id=question.question_id,
                    role=QuestionLinkRole.PRIMARY,
                    outcome_status=OutcomeStatus.SUPPORTS,
                )
            ],
        ),
        status=DatasetStatus.STAGED,
        created_by=str(other_user_id),
        created_by_user_id=owner_user_id,
        created_at=_ts(2),
        updated_at=_ts(2),
    )
    committed_dataset = Dataset(
        dataset_id=uuid4(),
        project_id=project.project_id,
        commit_hash="dataset-commit-2",
        primary_question_id=question.question_id,
        question_links=[
            QuestionLink(
                question_id=question.question_id,
                role=QuestionLinkRole.PRIMARY,
                outcome_status=OutcomeStatus.SUPPORTS,
            )
        ],
        commit_manifest=DatasetCommitManifest(
            files=[],
            question_links=[
                QuestionLink(
                    question_id=question.question_id,
                    role=QuestionLinkRole.PRIMARY,
                    outcome_status=OutcomeStatus.SUPPORTS,
                )
            ],
        ),
        status=DatasetStatus.COMMITTED,
        created_by="legacy-dataset-other",
        created_by_user_id=other_user_id,
        created_at=_ts(3),
        updated_at=_ts(3),
    )

    repo.projects.save(project)
    repo.questions.save(question)
    repo.datasets.save(staged_dataset)
    repo.datasets.save(committed_dataset)
    repo.notes.save(
        Note(
            note_id=uuid4(),
            project_id=project.project_id,
            raw_content="dataset note",
            targets=[
                EntityRef(
                    entity_type=EntityType.DATASET,
                    entity_id=staged_dataset.dataset_id,
                )
            ],
            status=NoteStatus.STAGED,
            created_at=_ts(4),
            updated_at=_ts(4),
        )
    )
    db_session.add(
        DatasetFileModel(
            file_id=str(uuid4()),
            dataset_id=str(staged_dataset.dataset_id),
            storage_id="storage-1",
            path="capture/alpha.bin",
            filename="alpha.bin",
            content_type="application/octet-stream",
            size_bytes=10,
            checksum="checksum-1",
            created_at=_ts(5),
        )
    )
    db_session.add(
        DatasetFileModel(
            file_id=str(uuid4()),
            dataset_id=str(staged_dataset.dataset_id),
            storage_id="storage-2",
            path="capture/beta.bin",
            filename="beta.bin",
            content_type="application/octet-stream",
            size_bytes=12,
            checksum="checksum-2",
            created_at=_ts(6),
        )
    )
    db_session.add(
        DatasetFileModel(
            file_id=str(uuid4()),
            dataset_id=str(committed_dataset.dataset_id),
            storage_id="storage-3",
            path="capture/other.bin",
            filename="other.bin",
            content_type="application/octet-stream",
            size_bytes=14,
            checksum="checksum-3",
            created_at=_ts(7),
        )
    )
    repo.commit()

    datasets, total_datasets = repo.query_datasets(
        project_id=project.project_id,
        status=DatasetStatus.STAGED.value,
        limit=1,
        offset=0,
    )
    created_datasets, created_total_datasets = repo.query_datasets(
        project_id=project.project_id,
        created_by=str(other_user_id),
    )
    files, total_files = repo.query_dataset_files(
        dataset_id=staged_dataset.dataset_id,
        limit=1,
        offset=1,
    )
    note_target_ids = repo.list_dataset_note_target_ids(staged_dataset.dataset_id)

    assert total_datasets == 1
    assert [item.dataset_id for item in datasets] == [staged_dataset.dataset_id]
    assert created_total_datasets == 1
    assert [item.dataset_id for item in created_datasets] == [committed_dataset.dataset_id]
    assert total_files == 2
    assert [item.path for item in files] == ["capture/beta.bin"]
    assert [item.path for item in repo.list_dataset_files(staged_dataset.dataset_id)] == [
        "capture/alpha.bin",
        "capture/beta.bin",
    ]
    assert note_target_ids == [repo.notes.list()[0].note_id]


@dataclass(frozen=True)
class LinkedEvidence:
    repo: SQLAlchemyLabTrackerRepository
    owner_user_id: UUID
    other_user_id: UUID
    question: Question
    joined_analysis: Analysis
    supported_claim: Claim
    other_claim: Claim
    linked_visualization: Visualization
    claim_edge: ClaimEdge


@pytest.fixture()
def evidence(db_session) -> LinkedEvidence:
    """Two creators have separate claims and figures, but one analysis uses both datasets."""
    repo = SQLAlchemyLabTrackerRepository(db_session)
    owner_user_id = uuid4()
    other_user_id = uuid4()
    _add_user(db_session, owner_user_id, "analysis-owner")
    _add_user(db_session, other_user_id, "analysis-other")
    project = Project(
        project_id=uuid4(),
        name="Analysis focus",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    question = Question(
        question_id=uuid4(),
        project_id=project.project_id,
        text="Analysis anchor",
        question_type=QuestionType.DESCRIPTIVE,
        status=QuestionStatus.ACTIVE,
        parent_question_ids=[],
        created_at=_ts(1),
        updated_at=_ts(1),
    )

    def dataset(sequence: int, owner: UUID, legacy_creator: str) -> Dataset:
        links = [
            QuestionLink(
                question_id=question.question_id,
                role=QuestionLinkRole.PRIMARY,
                outcome_status=OutcomeStatus.SUPPORTS,
            )
        ]
        return Dataset(
            dataset_id=uuid4(),
            project_id=project.project_id,
            commit_hash=f"dataset-commit-{sequence}",
            primary_question_id=question.question_id,
            question_links=links,
            commit_manifest=DatasetCommitManifest(files=[], question_links=links),
            status=DatasetStatus.COMMITTED,
            created_by=legacy_creator,
            created_by_user_id=owner,
            created_at=_ts(sequence + 1),
            updated_at=_ts(sequence + 1),
        )

    # The legacy strings deliberately disagree with the canonical user IDs.
    dataset_one = dataset(1, owner_user_id, str(other_user_id))
    dataset_two = dataset(2, other_user_id, "legacy-dataset-two")
    joined_analysis = Analysis(
        analysis_id=uuid4(),
        project_id=project.project_id,
        dataset_ids=[dataset_one.dataset_id, dataset_two.dataset_id],
        method_hash="method-1",
        code_version="code-1",
        status=AnalysisStatus.COMMITTED,
        executed_by="legacy-analysis-owner",
        executed_by_user_id=owner_user_id,
        executed_at=_ts(4),
        created_at=_ts(4),
        updated_at=_ts(4),
    )
    other_analysis = Analysis(
        analysis_id=uuid4(),
        project_id=project.project_id,
        dataset_ids=[dataset_two.dataset_id],
        method_hash="method-2",
        code_version="code-2",
        status=AnalysisStatus.STAGED,
        executed_by=str(owner_user_id),
        executed_by_user_id=other_user_id,
        executed_at=_ts(5),
        created_at=_ts(5),
        updated_at=_ts(5),
    )
    supported_claim = Claim(
        claim_id=uuid4(),
        project_id=project.project_id,
        statement="Supported claim",
        confidence=0.9,
        status=ClaimStatus.PROPOSED,
        supported_by_dataset_ids=[dataset_one.dataset_id],
        supported_by_analysis_ids=[joined_analysis.analysis_id],
        external_citations=[
            ExternalArtifactReference(
                source_system="doi",
                uri="doi:10.1101/repository-test",
                content_hash="sha256:paper",
            )
        ],
        created_by="trainee-a",
        created_at=_ts(6),
        updated_at=_ts(6),
    )
    other_claim = Claim(
        claim_id=uuid4(),
        project_id=project.project_id,
        statement="Other claim",
        confidence=0.5,
        status=ClaimStatus.PROPOSED,
        supported_by_dataset_ids=[dataset_two.dataset_id],
        supported_by_analysis_ids=[other_analysis.analysis_id],
        created_by="trainee-b",
        created_at=_ts(7),
        updated_at=_ts(7),
    )
    linked_visualization = Visualization(
        viz_id=uuid4(),
        analysis_id=joined_analysis.analysis_id,
        viz_type="heatmap",
        file_path="viz/heatmap.png",
        related_claim_ids=[supported_claim.claim_id],
        created_at=_ts(8),
        updated_at=_ts(8),
    )
    other_visualization = Visualization(
        viz_id=uuid4(),
        analysis_id=other_analysis.analysis_id,
        viz_type="scatter",
        file_path="viz/scatter.png",
        related_claim_ids=[other_claim.claim_id],
        created_at=_ts(9),
        updated_at=_ts(9),
    )

    repo.projects.save(project)
    repo.questions.save(question)
    repo.datasets.save(dataset_one)
    repo.datasets.save(dataset_two)
    repo.analyses.save(joined_analysis)
    repo.analyses.save(other_analysis)
    repo.claims.save(supported_claim)
    repo.claims.save(other_claim)
    claim_edge = ClaimEdge(
        edge_id=uuid4(),
        claim_id=supported_claim.claim_id,
        target_claim_id=other_claim.claim_id,
        relation=ClaimRelation.REFUTES,
        created_at=_ts(10),
    )
    repo.claim_edges.save(claim_edge)
    repo.visualizations.save(linked_visualization)
    repo.visualizations.save(other_visualization)
    repo.commit()

    return LinkedEvidence(
        repo=repo,
        owner_user_id=owner_user_id,
        other_user_id=other_user_id,
        question=question,
        joined_analysis=joined_analysis,
        supported_claim=supported_claim,
        other_claim=other_claim,
        linked_visualization=linked_visualization,
        claim_edge=claim_edge,
    )


def test_analysis_query_counts_a_multi_dataset_analysis_once(evidence):
    analyses, total = evidence.repo.query_analyses(
        question_id=evidence.question.question_id,
        status=AnalysisStatus.COMMITTED.value,
        created_by=str(evidence.owner_user_id),
        limit=1,
        offset=0,
    )
    assert total == 1
    assert [item.analysis_id for item in analyses] == [evidence.joined_analysis.analysis_id]


def test_claim_query_by_support_preserves_external_citations(evidence):
    claims, total = evidence.repo.query_claims(
        project_id=evidence.question.project_id,
        dataset_id=evidence.supported_claim.supported_by_dataset_ids[0],
        analysis_id=evidence.joined_analysis.analysis_id,
        limit=1,
        offset=0,
    )
    assert total == 1
    assert [item.claim_id for item in claims] == [evidence.supported_claim.claim_id]
    assert claims[0].external_citations == evidence.supported_claim.external_citations


def test_claim_query_resolves_creator_from_supporting_evidence(evidence):
    claims, total = evidence.repo.query_claims(
        project_id=evidence.question.project_id,
        created_by=str(evidence.other_user_id),
        limit=1,
        offset=0,
    )
    assert total == 1
    assert [item.claim_id for item in claims] == [evidence.other_claim.claim_id]


def test_visualization_query_by_claim_includes_all_analysis_datasets(evidence):
    visualizations, total = evidence.repo.query_visualizations(
        project_id=evidence.question.project_id,
        analysis_id=evidence.joined_analysis.analysis_id,
        claim_id=evidence.supported_claim.claim_id,
        limit=1,
        offset=0,
    )
    assert total == 1
    assert [item.viz_id for item in visualizations] == [evidence.linked_visualization.viz_id]
    assert visualizations[0].dataset_ids == sorted(evidence.joined_analysis.dataset_ids, key=str)


def test_claim_edge_query_preserves_the_direction_of_refutation(evidence):
    edges, total = evidence.repo.query_claim_edges(
        project_id=evidence.question.project_id,
        claim_id=evidence.supported_claim.claim_id,
        limit=1,
        offset=0,
    )
    assert total == 1
    assert edges == [evidence.claim_edge]


def test_query_entity_versions_filters_by_entity_and_change_set(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    entity_id = uuid4()
    change_set_id = uuid4()
    project = Project(
        project_id=uuid4(),
        name="Versioned project",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    source_note = Note(
        note_id=uuid4(),
        project_id=project.project_id,
        raw_content="version source",
        status=NoteStatus.COMMITTED,
        created_at=_ts(),
        updated_at=_ts(),
    )
    change_set = GraphChangeSet(
        change_set_id=change_set_id,
        project_id=project.project_id,
        source_note_id=source_note.note_id,
        source_note_ids=[source_note.note_id],
        model="test-model",
        prompt_version="test-prompt",
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    first = EntityVersion(
        version_id=uuid4(),
        entity_type=EntityType.QUESTION,
        entity_id=entity_id,
        version_number=1,
        snapshot={"text": "before"},
        created_at=_ts(1),
    )
    second = EntityVersion(
        version_id=uuid4(),
        entity_type=EntityType.QUESTION,
        entity_id=entity_id,
        version_number=2,
        snapshot={"text": "after"},
        change_set_id=change_set_id,
        committed_at=_ts(3),
        created_at=_ts(2),
    )
    other = EntityVersion(
        version_id=uuid4(),
        entity_type=EntityType.CLAIM,
        entity_id=uuid4(),
        version_number=1,
        snapshot={"statement": "other"},
        created_at=_ts(4),
    )
    repo.projects.save(project)
    db_session.flush()
    repo.notes.save(source_note)
    db_session.flush()
    repo.graph_change_sets.save(change_set)
    db_session.flush()
    repo.entity_versions.save(first)
    repo.entity_versions.save(second)
    repo.entity_versions.save(other)
    repo.commit()

    versions, total = repo.query_entity_versions(
        entity_type=EntityType.QUESTION.value,
        entity_id=entity_id,
        limit=10,
        offset=0,
    )
    committed_versions, committed_total = repo.query_entity_versions(
        change_set_id=change_set_id,
        limit=10,
        offset=0,
    )

    assert total == 2
    assert versions == [first, second]
    assert committed_total == 1
    assert committed_versions == [second]


def test_graph_change_set_commit_claim_is_conditional(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    project = Project(
        project_id=uuid4(),
        name="Claim project",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    source_note = Note(
        note_id=uuid4(),
        project_id=project.project_id,
        raw_content="claim source",
        status=NoteStatus.COMMITTED,
        created_at=_ts(),
        updated_at=_ts(),
    )
    change_set = GraphChangeSet(
        change_set_id=uuid4(),
        project_id=project.project_id,
        source_note_id=source_note.note_id,
        source_note_ids=[source_note.note_id],
        model="test-model",
        prompt_version="test-prompt",
        status=GraphChangeSetStatus.READY,
        created_at=_ts(1),
        updated_at=_ts(1),
    )
    repo.projects.save(project)
    db_session.flush()
    repo.notes.save(source_note)
    repo.graph_change_sets.save(change_set)
    repo.commit()

    claimed = repo.claim_graph_change_set_for_commit(change_set.change_set_id)
    second_claim = repo.claim_graph_change_set_for_commit(change_set.change_set_id)

    assert claimed is not None
    assert claimed.status == GraphChangeSetStatus.COMMITTING
    assert second_claim is None


def _attribution_change_set(db_session, repo, **attribution):  # noqa: ANN001, ANN202
    project = Project(
        project_id=uuid4(),
        name="Attribution project",
        status=ProjectStatus.ACTIVE,
        created_at=_ts(),
        updated_at=_ts(),
    )
    source_note = Note(
        note_id=uuid4(),
        project_id=project.project_id,
        raw_content="attribution source",
        status=NoteStatus.COMMITTED,
        created_at=_ts(),
        updated_at=_ts(),
    )
    change_set = GraphChangeSet(
        change_set_id=uuid4(),
        project_id=project.project_id,
        source_note_id=source_note.note_id,
        source_note_ids=[source_note.note_id],
        model="test-model",
        prompt_version="test-prompt",
        created_at=_ts(1),
        updated_at=_ts(1),
        **attribution,
    )
    repo.projects.save(project)
    db_session.flush()
    repo.notes.save(source_note)
    repo.graph_change_sets.save(change_set)
    repo.commit()
    return change_set


def test_graph_change_set_hydration_tolerates_free_text_attribution(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    reviewer_id = uuid4()
    _add_user(db_session, reviewer_id, "graph-reviewer")
    change_set = _attribution_change_set(
        db_session,
        repo,
        created_by="operator-1",
        review_assignee=str(reviewer_id),
    )

    loaded = repo.graph_change_sets.get(change_set.change_set_id)

    assert loaded is not None
    assert loaded.created_by == "operator-1"
    assert loaded.created_by_username is None
    assert loaded.review_assignee_username == "graph-reviewer"


def test_graph_change_set_hydration_resolves_uuid_attribution_usernames(db_session):
    repo = SQLAlchemyLabTrackerRepository(db_session)
    creator_id = uuid4()
    _add_user(db_session, creator_id, "graph-creator")
    change_set = _attribution_change_set(db_session, repo, created_by=str(creator_id))

    loaded = repo.graph_change_sets.get(change_set.change_set_id)

    assert loaded is not None
    assert loaded.created_by_username == "graph-creator"
