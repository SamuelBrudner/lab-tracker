from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest

from lab_tracker.models import (
    Dataset,
    DatasetCommitManifest,
    DatasetStatus,
    ExternalArtifactKind,
    QuestionLink,
    QuestionLinkRole,
)
from lab_tracker.provenance import build_dataset_provenance_document
from lab_tracker.provenance_ingestion import (
    dataset_manifest_from_datalad_manifest,
    dataset_manifest_from_dvc_manifest,
)
from tests.support.provenance import node_by_id


def test_dvc_manifest_imports_files_and_external_artifact():
    manifest = """
outs:
- md5: abc123
  size: 2048
  path: sub-001/behavior.nwb
- md5: def456.dir
  nfiles: 4
  size: 4096
  path: derivatives/plume-navigation
"""

    manifest_input = dataset_manifest_from_dvc_manifest(
        manifest,
        manifest_uri="dvc://lab/plume-navigation/raw.dvc?rev=abc123",
        metadata={"imported_by": "lab-tracker"},
        nwb_metadata={"Identifier": "nwb-001"},
        bids_metadata={"TaskName": "plume-navigation"},
    )

    assert [(file.path, file.checksum, file.size_bytes) for file in manifest_input.files] == [
        ("sub-001/behavior.nwb", "md5:abc123", 2048),
        ("derivatives/plume-navigation", "md5:def456.dir", 4096),
    ]
    assert manifest_input.metadata == {"imported_by": "lab-tracker"}
    assert manifest_input.nwb_metadata == {"Identifier": "nwb-001"}
    assert manifest_input.bids_metadata == {"TaskName": "plume-navigation"}
    artifact = manifest_input.external_artifacts[0]
    assert artifact.kind == ExternalArtifactKind.ENTITY
    assert artifact.source_system == "dvc"
    assert artifact.uri == "dvc://lab/plume-navigation/raw.dvc?rev=abc123"
    assert artifact.content_hash.startswith("sha256:")
    assert artifact.metadata["out_count"] == 2
    assert artifact.metadata["paths"] == [
        "sub-001/behavior.nwb",
        "derivatives/plume-navigation",
    ]


def test_dvc_manifest_accepts_float_formatted_size():
    manifest_input = dataset_manifest_from_dvc_manifest(
        {
            "outs": [
                {
                    "md5": "abc123",
                    "size": "2048.0",
                    "path": "sub-001/behavior.nwb",
                }
            ],
        },
        manifest_uri="dvc://lab/plume-navigation/raw.dvc?rev=abc123",
    )

    assert manifest_input.files[0].size_bytes == 2048


def test_datalad_manifest_import_exports_provenance_and_question_edge():
    dataset_id = UUID("aaaaaaaa-5555-5555-5555-aaaaaaaaaaaa")
    question_id = UUID("bbbbbbbb-6666-6666-6666-bbbbbbbbbbbb")
    manifest_input = dataset_manifest_from_datalad_manifest(
        {
            "dataset": "lab/plume-navigation",
            "commit": "abc123",
            "files": [
                {
                    "path": "sub-001/behavior.nwb",
                    "checksum": "sha256:file456",
                    "bytesize": 2048,
                }
            ],
            "nwb_metadata": {"Identifier": "nwb-001"},
            "bids_metadata": {"TaskName": "plume-navigation"},
        }
    )
    artifact = manifest_input.external_artifacts[0]
    question_link = QuestionLink(
        question_id=question_id,
        role=QuestionLinkRole.PRIMARY,
    )
    dataset = Dataset(
        dataset_id=dataset_id,
        project_id=uuid4(),
        commit_hash="commit-imported-datalad",
        primary_question_id=question_id,
        question_links=[question_link],
        commit_manifest=DatasetCommitManifest(
            files=manifest_input.files,
            external_artifacts=manifest_input.external_artifacts,
            metadata=manifest_input.metadata,
            nwb_metadata=manifest_input.nwb_metadata,
            bids_metadata=manifest_input.bids_metadata,
            question_links=[question_link],
        ),
        status=DatasetStatus.COMMITTED,
    )

    document = build_dataset_provenance_document("http://example.test", dataset)

    commit_id = (
        "http://example.test/datasets/aaaaaaaa-5555-5555-5555-aaaaaaaaaaaa/provenance/commit"
    )
    file_id = (
        "http://example.test/datasets/aaaaaaaa-5555-5555-5555-aaaaaaaaaaaa/"
        "provenance/files/sub-001%2Fbehavior.nwb"
    )
    question_link_id = (
        "http://example.test/datasets/aaaaaaaa-5555-5555-5555-aaaaaaaaaaaa/"
        "provenance/question-links/bbbbbbbb-6666-6666-6666-bbbbbbbbbbbb"
    )
    commit_node = node_by_id(document, commit_id)
    artifact_node = node_by_id(document, artifact.uri)
    question_link_node = node_by_id(document, question_link_id)

    assert artifact.uri == "datalad://lab/plume-navigation?commit=abc123"
    assert artifact.content_hash.startswith("sha256:")
    assert artifact.metadata["commit"] == "abc123"
    assert artifact.metadata["paths"] == ["sub-001/behavior.nwb"]
    assert {"@id": file_id} in commit_node["used"]
    assert {"@id": artifact.uri} in commit_node["used"]
    assert commit_node["questionLink"] == [{"@id": question_link_node["@id"]}]
    assert artifact_node["@type"] == "prov:Entity"
    assert artifact_node["externalSourceSystem"] == "datalad"


def test_datalad_manifest_accepts_float_formatted_bytesize():
    manifest_input = dataset_manifest_from_datalad_manifest(
        {
            "dataset": "lab/plume-navigation",
            "files": [
                {
                    "path": "sub-001/behavior.nwb",
                    "checksum": "sha256:file456",
                    "bytesize": "2048.0",
                }
            ],
        }
    )

    assert manifest_input.files[0].size_bytes == 2048


def test_dvc_import_keeps_quoted_file_names_and_distinguishes_their_manifests():
    def load(sample):
        return dataset_manifest_from_dvc_manifest(
            f"""
outs:
- path: "sample #{sample}.csv"  # sample number is part of the name
  md5: raw
- path: '001'
  md5: first
- path: "false"
  md5: flag
- path: 'null'
  md5: missing
- path: run#2.csv  # keep this suffix
  md5: run
""",
            manifest_uri="dvc://lab/run.dvc",
        )

    first, second = load(1), load(2)
    assert [(file.path, file.checksum) for file in first.files] == [
        ("sample #1.csv", "md5:raw"),
        ("001", "md5:first"),
        ("false", "md5:flag"),
        ("null", "md5:missing"),
        ("run#2.csv", "md5:run"),
    ]
    assert first.external_artifacts[0].metadata["paths"] == [file.path for file in first.files]
    assert first.external_artifacts[0].content_hash != second.external_artifacts[0].content_hash


def test_datalad_json_lines_and_arrays_keep_every_file_and_the_revision():
    files = [{"path": "one", "checksum": "a"}, {"path": "two", "checksum": "b"}]
    for body in (json.dumps(files, indent=2), "\n".join(map(json.dumps, files))):
        imported = dataset_manifest_from_datalad_manifest(
            body, dataset_uri="datalad://lab/data?view=all&commit=old#sample", commit="new/run"
        )
        assert [(item.path, item.checksum) for item in imported.files] == [
            ("one", "a"),
            ("two", "b"),
        ]
        link = urlsplit(imported.external_artifacts[0].uri)
        assert parse_qs(link.query) == {"view": ["all"], "commit": ["new/run"]}
        assert link.fragment == "sample"


@pytest.mark.parametrize("source", ["datalad", "dvc"])
def test_import_requires_complete_files_and_exact_byte_counts(source):
    def load(*files):
        if source == "dvc":
            return dataset_manifest_from_dvc_manifest(
                {"outs": list(files)}, manifest_uri="dvc://lab/run.dvc"
            )
        return dataset_manifest_from_datalad_manifest(files, dataset_uri="lab/run")

    sample = {"path": "input", "checksum": "first", "size": "9007199254740993.0"}
    assert load(sample).files[0].size_bytes == 9007199254740993
    with pytest.raises(ValueError, match="path"):
        load(sample, {"checksum": "missing-file-name"})
    for size in ["-1", "1.7"]:
        with pytest.raises(ValueError, match="size"):
            load(sample, {"path": "output", "checksum": "next", "size": size})


def test_json_file_sizes_cannot_round_to_a_different_whole_byte_count():
    data = '{"path":"p","checksum":"a","size":9007199254740993.0}'
    imported = dataset_manifest_from_datalad_manifest(data, dataset_uri="lab/run")
    assert imported.files[0].size_bytes == 9007199254740993
    with pytest.raises(ValueError, match="size"):
        dataset_manifest_from_dvc_manifest(
            '{"outs":[{"path":"p","md5":"a","size":1.00000000000000001}]}',
            manifest_uri="dvc://lab/run.dvc",
        )
