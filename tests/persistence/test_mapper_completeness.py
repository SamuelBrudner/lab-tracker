"""Inventory column names referenced by each read, insert and update mapper.

This catches schema drift. Value and relationship round trips are exercised in
test_sqlalchemy_mappers.py and test_sqlalchemy_repository.py.
"""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Callable
from functools import cache
from textwrap import dedent
from typing import Any

import pytest

import lab_tracker.collection_db_models as collection_db_models
import lab_tracker.db_models as db_models
from lab_tracker import sqlalchemy_mappers
from lab_tracker.sqlalchemy_mapper_parts import projects as project_mappers
from lab_tracker.sqlalchemy_repository_parts import collections as collection_repository
from lab_tracker.sqlalchemy_repository_parts import (
    graph_batches,
    graph_drafts,
    ownership,
    supervision,
    usage,
)
from lab_tracker.sqlalchemy_repository_parts.core import (
    SQLAlchemyGroupMembershipRepository,
    SQLAlchemyProjectMembershipRepository,
)


def _camel_to_snake(name: str) -> str:
    # AcquisitionOutputModel -> acquisition_output ; NoteTargetModel -> note_target
    name = name[:-5] if name.endswith("Model") else name
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


# The note hash is derived from metadata. A link's creation time never changes.
_ALLOW = {
    "note_from_model": {"evidence_content_hash"},
    "apply_provenance_link_to_model": {"created_at"},
}

# Junction/link models whose columns are handled inside a parent entity's
# functions rather than a same-named function slice; skip the per-slice check.
_JUNCTION_MODELS = {
    "AnalysisDatasetModel",
    "ClaimAnalysisModel",
    "ClaimDatasetModel",
    "ClaimQuestionModel",
    "VisualizationClaimModel",
    "QuestionParentModel",
    "ExplorationNodeEdgeModel",
    "NoteTargetModel",
    "DatasetQuestionLinkModel",
}


# Models whose domain<->ORM mapping lives outside ``sqlalchemy_mappers.py``.
# Each entry lists the functions that build the row and/or rebuild the domain
# object, so a column added to the model but not to these functions fails here.
_EXTERNAL_MAPPERS: dict[str, tuple[Callable[..., Any], ...]] = {
    "ProjectMembershipModel": (
        sqlalchemy_mappers.project_membership_to_model,
        SQLAlchemyProjectMembershipRepository._from_row,
        sqlalchemy_mappers.apply_project_membership_to_model,
    ),
    "EvidenceBundleModel": (
        sqlalchemy_mappers.evidence_bundle_record_to_model,
        sqlalchemy_mappers.evidence_bundle_record_from_model,
    ),
    "ProjectModel": (
        project_mappers.project_to_model,
        project_mappers.project_from_model,
        project_mappers.apply_project_to_model,
    ),
    "ProjectGroupModel": (
        project_mappers.project_group_to_model,
        project_mappers.project_group_from_model,
        project_mappers.apply_project_group_to_model,
    ),
    "GroupMembershipModel": (
        SQLAlchemyGroupMembershipRepository._from_row,
        SQLAlchemyGroupMembershipRepository._to_model,
        SQLAlchemyGroupMembershipRepository._apply_to_model,
    ),
    "GraphDraftBatchSettingsModel": (
        graph_batches.settings_to_model,
        graph_batches.apply_settings_to_model,
        graph_batches.settings_from_model,
    ),
    "GraphDraftBatchRunModel": (
        graph_batches.run_to_model,
        graph_batches.apply_run_to_model,
        graph_batches.run_from_model,
    ),
    "ReviewEmailOutboxModel": (
        graph_batches.email_delivery_to_model,
        graph_batches.apply_email_delivery_to_model,
        graph_batches.email_delivery_from_model,
    ),
    "GraphChangeOperationModel": (
        graph_drafts.operation_to_model,
        graph_drafts.operation_from_model,
    ),
    "GraphChangeSetModel": (
        graph_drafts.change_set_to_model,
        graph_drafts.apply_change_set_to_model,
        graph_drafts.change_set_from_model,
    ),
    "SupervisionEdgeModel": (
        supervision.supervision_edge_to_model,
        supervision.supervision_edge_from_model,
        supervision.apply_supervision_edge_to_model,
    ),
    "UsageEventModel": (usage.usage_event_to_model, usage.usage_event_from_model),
    "UsageEventRollupModel": (
        usage.usage_event_rollup_to_model,
        usage.usage_event_rollup_from_model,
    ),
    "OwnershipReassignmentModel": (ownership.ownership_reassignment_from_model,),
    "RecordExportEventModel": (ownership.record_export_event_from_model,),
    "AcquisitionCollectionModel": (collection_repository._collection_from_row,),
    "AcquisitionCollectionSnapshotModel": (collection_repository._snapshot_from_row,),
    "AcquisitionCollectionCaptureModel": (collection_repository._capture_from_row,),
}

# ORM models with no domain<->ORM mapper to guard. Keyed by model name with the
# reason, so a new model cannot silently join this list.
_UNGUARDED_MODELS: dict[str, str] = {
    "CreateReceiptModel": "The API reads the retry receipt directly. It has no domain object.",
    "UserModel": "auth.py uses the ORM row directly; there is no domain dataclass.",
    "PersonalAccessTokenModel": "auth.py uses the ORM row directly; no domain dataclass.",
    "DeviceTokenModel": "auth.py uses the ORM row directly; no domain dataclass.",
    "DeviceEnrollmentModel": "auth.py uses the ORM row directly; no domain dataclass.",
    "InvitationModel": "auth.py uses the ORM row directly; no domain dataclass.",
    "DatasetFileModel": (
        "DatasetFile is a deliberate projection (file_id/path/checksum/size) of the row; "
        "file_commands.py owns the row lifecycle."
    ),
    "ExperimentDatasetModel": "Junction row written and read inline by the experiments repository.",
    "ExperimentSessionModel": "Junction row written and read inline by the experiments repository.",
    "AcquisitionCollectionManifestModel": (
        "Immutable manifest blob stored and read column-by-column in save_manifest/get_manifest."
    ),
}


@cache
def _field_references(function: Callable[..., Any]) -> set[str]:
    """Collect attribute and keyword names, ignoring comments and docstrings."""
    fields = set()
    for node in ast.walk(ast.parse(dedent(inspect.getsource(function)))):
        if isinstance(node, ast.Attribute):
            fields.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            fields.add(node.arg)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            fields.add(node.args[1].value)
    return fields


def _mapper_fields(function: Callable[..., Any]) -> set[str]:
    """Include the immediate helpers used by this direction only."""
    fields = _field_references(function).copy()
    for name in function.__code__.co_names:
        helper = function.__globals__.get(name)
        if inspect.isfunction(helper) and helper.__module__ == function.__module__:
            fields.update(_field_references(helper))
    return fields


def _mappers_for(model_name: str) -> tuple[Callable[..., Any], ...]:
    if model_name in _EXTERNAL_MAPPERS:
        return _EXTERNAL_MAPPERS[model_name]
    name = _camel_to_snake(model_name)
    create = getattr(sqlalchemy_mappers, f"{name}_to_model", None)
    read = getattr(sqlalchemy_mappers, f"{name}_from_model", None)
    update = getattr(sqlalchemy_mappers, f"apply_{name}_to_model", None)
    if create is None or read is None:
        return ()
    return (create, read, update) if update else (create, read)


def _all_orm_models() -> dict[str, type]:
    return {mapper.class_.__name__: mapper.class_ for mapper in db_models.Base.registry.mappers}


def test_every_orm_model_is_guarded_or_explicitly_unguarded() -> None:
    # Import side effect: collection models register on the shared Base.
    assert collection_db_models.AcquisitionCollectionModel.__name__ in _all_orm_models()
    guarded = {name for name in _all_orm_models() if _mappers_for(name)} | _JUNCTION_MODELS
    unaccounted = sorted(set(_all_orm_models()) - guarded - set(_UNGUARDED_MODELS))
    assert not unaccounted, (
        "ORM models without a mapper-completeness guard; add them to _EXTERNAL_MAPPERS "
        f"or, with a reason, to _UNGUARDED_MODELS: {unaccounted}"
    )
    declared = set(_EXTERNAL_MAPPERS) | set(_UNGUARDED_MODELS) | _JUNCTION_MODELS
    stale = sorted(declared - set(_all_orm_models()))
    assert not stale, f"Registry names models that no longer exist: {stale}"
    overlap = sorted(set(_UNGUARDED_MODELS) & guarded)
    assert not overlap, f"Models both guarded and marked unguarded: {overlap}"


@pytest.mark.parametrize(
    ("model_name", "mapper"),
    [
        (name, mapper)
        for name in sorted(_all_orm_models())
        if name not in _JUNCTION_MODELS
        for mapper in _mappers_for(name)
    ],
)
def test_each_mapper_references_its_columns(model_name: str, mapper: Callable[..., Any]) -> None:
    model = _all_orm_models()[model_name]
    fields = _mapper_fields(mapper)
    updating = mapper.__name__.lstrip("_").startswith("apply_")
    missing = [
        col.key
        for col in model.__table__.columns
        if not (updating and col.primary_key)
        and col.key not in _ALLOW.get(mapper.__name__, set())
        and col.key not in fields
    ]
    assert not missing, f"{model_name} via {mapper.__qualname__}: missing {missing}"
