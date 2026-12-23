"""Long-lived record formats and constraints on a fully upgraded SQLite database.

Schema parity covers ordinary table, column and index drift. These contracts
also matter if a change to the models and migrations agrees on both sides.
"""

from pathlib import Path

import pytest
from sqlalchemy import inspect

from tests.support.database import copy_app_database, create_test_engine


@pytest.fixture(scope="module")
def schema(_empty_app_database: Path, tmp_path_factory: pytest.TempPathFactory):
    snapshot = tmp_path_factory.mktemp("upgraded") / "records.db"
    copy_app_database(_empty_app_database, snapshot)
    engine = create_test_engine(f"sqlite+pysqlite:///{snapshot}")
    try:
        yield inspect(engine)
    finally:
        engine.dispose()


def test_retired_reviews_and_extracted_note_data_stay_removed(schema):
    assert set(schema.get_table_names()).isdisjoint(
        {
            "dataset_reviews",
            "daily_graph_reviews",
            "daily_graph_review_change_sets",
            "note_extracted_entities",
            "note_tag_suggestions",
        }
    )
    for table, removed in [
        ("projects", {"review_policy"}),
        ("questions", {"created_from", "source_provenance"}),
        ("datasets", {"manifest_extraction_provenance"}),
    ]:
        assert removed.isdisjoint(c["name"] for c in schema.get_columns(table)), table


@pytest.mark.parametrize(
    "table",
    [
        "questions",
        "datasets",
        "notes",
        "sessions",
        "analyses",
        "claims",
        "exploration_nodes",
        "goals",
        "visualizations",
    ],
)
def test_generated_records_retain_origin_and_review_link(schema, table):
    columns = {col["name"] for col in schema.get_columns(table)}
    assert {"origin", "origin_provider", "origin_model", "origin_prompt_version"} <= columns
    assert ("change_set_id", "graph_change_sets") in references(schema, table)


def references(schema, table):
    return {
        (column, key["referred_table"])
        for key in schema.get_foreign_keys(table)
        for column in key["constrained_columns"]
    }


@pytest.mark.parametrize(
    "table",
    [
        "project_groups",
        "projects",
        "questions",
        "question_refactors",
        "datasets",
        "notes",
        "graph_change_sets",
        "graph_draft_batch_runs",
        "sessions",
        "claims",
        "exploration_nodes",
        "entity_versions",
        "goals",
        "goal_links",
        "visualizations",
        "project_memberships",
        "group_memberships",
        "claim_edges",
        "ownership_reassignments",
        "record_export_events",
    ],
)
def test_attributed_records_link_to_the_creating_user(schema, table):
    assert ("created_by_user_id", "users") in references(schema, table)


@pytest.mark.parametrize(
    "table, links",
    [
        ("analyses", {"executed_by_user_id": "users"}),
        ("claim_edges", {"claim_id": "claims", "target_claim_id": "claims"}),
        (
            "exploration_nodes",
            {
                "project_id": "projects",
                "invalidates_node_id": "exploration_nodes",
                "invalidates_claim_id": "claims",
            },
        ),
        (
            "exploration_node_edges",
            {"source_node_id": "exploration_nodes", "target_node_id": "exploration_nodes"},
        ),
        ("entity_versions", {"change_set_id": "graph_change_sets"}),
        ("supervision_edges", {"supervisor_user_id": "users", "supervisee_user_id": "users"}),
        ("ownership_reassignments", {"from_user_id": "users", "to_user_id": "users"}),
        ("record_export_events", {"user_id": "users", "group_id": "project_groups"}),
        ("usage_events", {"project_id": "projects"}),
        ("usage_event_rollups", {"project_id": "projects"}),
        ("invitations", {"consumed_by_user_id": "users"}),
        ("personal_access_tokens", {"user_id": "users"}),
    ],
)
def test_links_still_reference_the_correct_records(schema, table, links):
    assert set(links.items()) <= references(schema, table)


@pytest.mark.parametrize(
    "table, fields",
    [
        ("questions", {"terminal_reason"}),
        ("datasets", {"terminal_reason", "manifest_external_artifacts"}),
        ("analyses", {"terminal_reason", "external_artifacts"}),
        (
            "claims",
            {
                "terminal_reason",
                "external_citations",
                "falsification_criteria",
                "verification_plan",
                "refuting_outcome",
            },
        ),
        (
            "visualizations",
            {
                "asset_storage_id",
                "asset_filename",
                "asset_content_type",
                "asset_size_bytes",
                "asset_checksum",
            },
        ),
        ("entity_versions", {"version_number", "snapshot", "committed_at", "change_set_id"}),
        (
            "graph_change_sets",
            {
                "submitted_at",
                "submitted_by",
                "reviewed_at",
                "reviewed_by",
                "review_note",
                "source_note_ids",
                "batch_key",
                "batch_window_start",
                "batch_window_end",
            },
        ),
        ("graph_change_operations", {"review_note"}),
        ("ownership_reassignments", {"record_counts", "reason", "created_by"}),
        ("record_export_events", {"project_ids", "record_counts", "created_by"}),
        ("invitations", {"token_hash", "expires_at", "consumed_at", "revoked_at"}),
        (
            "personal_access_tokens",
            {"token_hash", "role", "read_only", "last_used_at", "expires_at", "revoked_at"},
        ),
    ],
)
def test_existing_evidence_and_audit_fields_remain_readable(schema, table, fields):
    assert fields <= {column["name"] for column in schema.get_columns(table)}


@pytest.mark.parametrize("table", ["usage_events", "usage_event_rollups"])
def test_usage_metrics_have_no_free_text_or_json_fields(schema, table):
    columns = schema.get_columns(table)
    assert {
        "project_id",
        "principal_type",
        "actor_role",
        "surface",
        "outcome",
        "verb",
        "resource_type",
    } <= {column["name"] for column in columns}
    for column in columns:
        kind = str(column["type"]).upper()
        assert "TEXT" not in kind and "JSON" not in kind, column["name"]


def test_goals_can_span_projects_but_each_link_requires_a_slot(schema):
    goal = {col["name"]: col for col in schema.get_columns("goals")}
    link = {col["name"]: col for col in schema.get_columns("goal_links")}
    assert goal["project_id"]["nullable"]
    assert not link["slot"]["nullable"]


def test_review_batch_keys_are_unique(schema):
    assert any(
        constraint["column_names"] == ["batch_key"]
        for constraint in schema.get_unique_constraints("graph_change_sets")
    )
