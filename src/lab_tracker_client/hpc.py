"""Offline-first HPC provenance capture helpers for Lab Tracker clients."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lab_tracker.file_watch import is_link, open_regular_file_within
from lab_tracker.models import NoteMetadataScalar
from lab_tracker_client import outbox as _outbox
from lab_tracker_client import run_outbox
from lab_tracker_client.client import (
    CAPTURE_HOST_METADATA_KEYS,
    DECLARED_TARGET_SOURCE_KEY,
    LabTracker,
    LTValidationError,
    build_evidence_metadata,
    capture_host_metadata,
    declared_target_source_for,
    resolve_declared_question,
    validate_declared_target_source,
)
from lab_tracker_client.gitinfo import (
    dirty_label,
    dirty_metadata,
    dirty_state_fields,
    git_dirty_state,
    git_head_commit,
    git_timeout_seconds,
    head_commit_fields,
    worktree_tree_id,
)
from lab_tracker_client.redaction import redact_argv, redact_capture_text
from lab_tracker_client.run_outbox import (
    artifact_payload,
    json_mapping,
    non_empty,
    optional_str,
    string_list,
)

CONFIG_VERSION = 1
EVENT_VERSION = 1
DEFAULT_CONFIG_RELATIVE_PATH = Path(".lab-tracker") / "hpc.json"
DEFAULT_OUTBOX = ".lab-tracker/outbox/hpc"
DEFAULT_MANIFEST_PATTERN = "lab-tracker-hpc-run.json"
HPC_EVIDENCE_PROVIDER = "hpc-outbox"
HPC_EVIDENCE_ADAPTER = "lt-hpc"
ALLOWED_EVENT_TYPES = {"submit", "begin", "finish"}
_UTF8_MAX_BYTES_PER_CHAR = 4
# ``lt hpc submit`` records each accepted job's run in the submit directory
# (``<submit dir>/.lab-tracker/hpc-runs/job-<id>.json``) so a job started with
# ``--export=NONE`` -- and the TaskEpilog -- can find its run from Slurm's own
# ``SLURM_SUBMIT_DIR`` and ``SLURM_JOB_ID`` alone.
SUBMIT_MANIFEST_DIR = Path(".lab-tracker") / "hpc-runs"
SUBMIT_MANIFEST_VERSION = 1
SUBMIT_MANIFEST_KIND = "lab-tracker-hpc-submit"
EPILOG_ENABLED_ENV = "LAB_TRACKER_HPC_EPILOG_ENABLED"
_OFF_VALUES = frozenset({"0", "false", "no", "off"})
# At most this many ``slurm-*.out`` files per folder are left out of a
# recomputed worktree tree.
_MAX_JOB_LOGS = 1_000


# Preserve the adapter's public names for existing callers.
JsonObject = _outbox.JsonObject
HpcSyncResult = run_outbox.RunSyncResult
TERMINAL_SYNC_STATES = run_outbox.TERMINAL_SYNC_STATES
event_path = run_outbox.event_path
utc_now = run_outbox.utc_now


@dataclass
class HpcConfig:
    """Configuration for a consumer repository or HPC checkout."""

    project_id: str
    cluster: str
    scheduler: str = "slurm"
    outbox: str = DEFAULT_OUTBOX
    default_question_id: str | None = None
    version: int = CONFIG_VERSION
    config_path: Path | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {
            "version": self.version,
            "project_id": self.project_id,
            "cluster": self.cluster,
            "scheduler": self.scheduler,
            "outbox": self.outbox,
        }
        if self.default_question_id:
            payload["default_question_id"] = self.default_question_id
        return payload

    def outbox_path(self) -> Path:
        override = os.getenv("LAB_TRACKER_HPC_OUTBOX")
        configured = Path(override or self.outbox).expanduser()
        if configured.is_absolute():
            return configured.resolve()
        root = Path.cwd()
        if self.config_path is not None:
            root = (
                self.config_path.parent.parent
                if self.config_path.parent.name == ".lab-tracker"
                else self.config_path.parent
            )
        return (root / configured).resolve()


@dataclass(frozen=True)
class SbatchJob:
    """Parsed Slurm job identity from sbatch output."""

    job_id: str
    array_task_id: str | None = None
    cluster: str | None = None


def default_config_path(start: str | Path | None = None) -> Path:
    return Path(start or Path.cwd()).expanduser().resolve() / DEFAULT_CONFIG_RELATIVE_PATH


def find_config_path(start: str | Path | None = None) -> Path | None:
    env_path = os.getenv("LAB_TRACKER_HPC_CONFIG")
    if env_path:
        return Path(env_path).expanduser().resolve()
    cursor = Path(start or Path.cwd()).expanduser().resolve()
    if cursor.is_file():
        cursor = cursor.parent
    for parent in (cursor, *cursor.parents):
        candidate = parent / DEFAULT_CONFIG_RELATIVE_PATH
        if candidate.exists():
            return candidate
    if start is None:
        # Inside a job started with --export=NONE (no LAB_TRACKER_HPC_CONFIG)
        # whose working directory is outside the checkout: the submit
        # manifest names the config the job was submitted with.
        manifest = find_submit_manifest()
        configured = optional_str(manifest.get("config")) if manifest else None
        if configured and Path(configured).expanduser().exists():
            return Path(configured).expanduser().resolve()
    return None


def init_config(
    *,
    project_id: str,
    cluster: str,
    scheduler: str = "slurm",
    outbox: str = DEFAULT_OUTBOX,
    default_question_id: str | None = None,
    config_path: str | Path | None = None,
    force: bool = False,
) -> HpcConfig:
    path = Path(config_path).expanduser().resolve() if config_path else default_config_path()
    if path.exists() and not force:
        raise LTValidationError(f"HPC config already exists: {path}")
    config = HpcConfig(
        project_id=non_empty(project_id, "project_id"),
        cluster=non_empty(cluster, "cluster"),
        scheduler=non_empty(scheduler, "scheduler"),
        outbox=non_empty(outbox, "outbox"),
        default_question_id=default_question_id,
        config_path=path,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    _outbox.write_json_atomic(path, config.to_dict())
    config.outbox_path().mkdir(parents=True, exist_ok=True)
    return config


def load_config(
    *,
    config_path: str | Path | None = None,
    start: str | Path | None = None,
) -> HpcConfig:
    path = Path(config_path).expanduser().resolve() if config_path else find_config_path(start)
    if path is None or not path.exists():
        raise LTValidationError(
            "HPC config not found. Run 'lt hpc init' or set LAB_TRACKER_HPC_CONFIG."
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LTValidationError(f"HPC config is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise LTValidationError("HPC config must be a JSON object.")
    config = HpcConfig(
        version=int(payload.get("version") or CONFIG_VERSION),
        project_id=non_empty(str(payload.get("project_id") or ""), "project_id"),
        cluster=non_empty(str(payload.get("cluster") or ""), "cluster"),
        scheduler=non_empty(str(payload.get("scheduler") or "slurm"), "scheduler"),
        outbox=non_empty(str(payload.get("outbox") or DEFAULT_OUTBOX), "outbox"),
        default_question_id=optional_str(payload.get("default_question_id")),
        config_path=path,
    )
    if config.version != CONFIG_VERSION:
        raise LTValidationError(
            f"Unsupported HPC config version {config.version}; expected {CONFIG_VERSION}."
        )
    return config


def resolve_outbox_path(repo_root: str | Path) -> tuple[Path, str | None]:
    """Return ``(outbox, error-detail)`` for the HPC adapter outbox of ``repo_root``.

    Mirrors ``lab_tracker_client.repo.resolve_outbox_path``: without ``hpc.json``
    the default outbox (``LAB_TRACKER_HPC_OUTBOX`` or ``.lab-tracker/outbox/hpc``
    under ``repo_root``) is returned with no error; a config that exists but
    cannot be loaded returns that default plus the load error, so ``lt outbox``
    still finds queued events and reports the broken config.
    """

    root = Path(repo_root).expanduser().resolve()
    override = os.getenv("LAB_TRACKER_HPC_OUTBOX")
    fallback = Path(override).expanduser() if override else root / DEFAULT_OUTBOX
    if not fallback.is_absolute():
        fallback = root / fallback
    fallback = fallback.resolve()
    config_path = find_config_path(root)
    if config_path is None:
        return fallback, None
    try:
        return load_config(config_path=config_path).outbox_path(), None
    except Exception as exc:  # noqa: BLE001 - a broken config must not hide queued events.
        return fallback, f"HPC config could not be loaded ({exc}); using {fallback}"


def new_run_id(prefix: str = "hpc") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}-{uuid.uuid4().hex[:8]}"


def make_event(
    config: HpcConfig,
    *,
    event_type: str,
    run_id: str | None = None,
    event_id: str | None = None,
    observed_at: str | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    command: Sequence[str] | None = None,
    cwd: str | Path | None = None,
    scheduler: Mapping[str, Any] | None = None,
    source: Mapping[str, Any] | None = None,
    artifacts: Sequence[Mapping[str, Any]] | None = None,
    metrics: Mapping[str, Any] | None = None,
    log_excerpt: str | None = None,
    summary: str | None = None,
) -> JsonObject:
    resolved_event_type = _event_type(event_type)
    resolved_cwd = str(Path(cwd or Path.cwd()).expanduser().resolve())
    resolved_run_id = non_empty(run_id or os.getenv("LAB_TRACKER_HPC_RUN_ID") or new_run_id())
    resolved_summary = summary or _default_summary(resolved_event_type, resolved_run_id)
    resolved_project_id = non_empty(project_id or config.project_id, "project_id")
    resolved_question_id, question_id_source = resolve_declared_question(
        optional_str(question_id),
        optional_str(config.default_question_id)
        if resolved_project_id == config.project_id
        else None,
    )
    resolved_dataset_ids = [str(item) for item in dataset_ids or [] if str(item).strip()]
    resolved_tags = [str(item) for item in tags or [] if str(item).strip()]
    job = dict(scheduler or {})
    if (
        resolved_event_type == "finish"
        and not job.get("state")
        and job.get("exit_code") is not None
    ):
        job["state"] = _state_from_exit_code(job["exit_code"])
    payload: JsonObject = {
        "version": EVENT_VERSION,
        "run_id": resolved_run_id,
        "event_id": event_id or uuid.uuid4().hex,
        "event_type": resolved_event_type,
        "observed_at": observed_at or utc_now(),
        "project_id": resolved_project_id,
        "question_id": resolved_question_id,
        "question_id_source": question_id_source,
        "dataset_ids": resolved_dataset_ids,
        "tags": resolved_tags,
        "command": [str(item) for item in command or []],
        "cwd": resolved_cwd,
        "source": {
            **git_context(resolved_cwd),
            **dict(source or {}),
        },
        "scheduler": {
            "kind": config.scheduler,
            "cluster": config.cluster,
            **job,
        },
        "artifacts": [artifact_payload(item) for item in artifacts or []],
        "metrics": json_mapping(metrics or {}),
        "log_excerpt": log_excerpt or "",
        "summary": resolved_summary,
        "capture_id": resolved_run_id,
        "capture_kind": "hpc_run_event",
        "adapter": HPC_EVIDENCE_ADAPTER,
        "sink": "staged-note",
        "context": {
            "project_id": resolved_project_id,
            "question_id": resolved_question_id,
            "dataset_ids": resolved_dataset_ids,
            "tags": resolved_tags,
        },
        "payload": {
            "title": f"HPC {resolved_event_type} {resolved_run_id}",
            "summary": resolved_summary,
            "status": "staged",
        },
        "host": json_mapping(capture_host_metadata()),
        "sync": {"status": "pending", "attempts": 0},
    }
    return validate_event(payload)


def write_event(event: Mapping[str, Any], outbox: str | Path) -> Path:
    return run_outbox.write_event(validate_event(dict(event)), outbox)


def read_event(path: str | Path) -> JsonObject:
    resolved = Path(path).expanduser()
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LTValidationError(f"HPC event is not valid JSON: {resolved}") from exc
    if not isinstance(payload, dict):
        raise LTValidationError(f"HPC event must be a JSON object: {resolved}")
    return validate_event(payload)


def validate_event(payload: Mapping[str, Any]) -> JsonObject:
    event = dict(payload)
    version = int(event.get("version") or EVENT_VERSION)
    if version != EVENT_VERSION:
        raise LTValidationError(
            f"Unsupported HPC event version {version}; expected {EVENT_VERSION}."
        )
    event["version"] = version
    event["run_id"] = non_empty(str(event.get("run_id") or ""), "run_id")
    event["event_id"] = non_empty(str(event.get("event_id") or ""), "event_id")
    event["event_type"] = _event_type(str(event.get("event_type") or ""))
    event["observed_at"] = non_empty(str(event.get("observed_at") or ""), "observed_at")
    event["project_id"] = non_empty(str(event.get("project_id") or ""), "project_id")
    event["question_id"] = optional_str(event.get("question_id"))
    # Legacy events recorded no source: None means "not recorded", not a guess.
    event["question_id_source"] = validate_declared_target_source(event.get("question_id_source"))
    event["dataset_ids"] = string_list(event.get("dataset_ids"))
    event["tags"] = string_list(event.get("tags"))
    # Also scrub events written before command redaction was introduced.
    command = event.get("command")
    event["command"] = redact_argv(command if isinstance(command, list) else string_list(command))
    event["cwd"] = str(event.get("cwd") or "")
    event["source"] = json_mapping(event.get("source") or {})
    event["scheduler"] = json_mapping(event.get("scheduler") or {})
    event["artifacts"] = [artifact_payload(item) for item in event.get("artifacts") or []]
    event["metrics"] = json_mapping(event.get("metrics") or {})
    # Scrub scheduler output and manifest logs, including previously queued events.
    event["log_excerpt"] = redact_capture_text(str(event.get("log_excerpt") or ""))
    event["summary"] = str(event.get("summary") or "")
    event["host"] = json_mapping(event.get("host") or {})
    event["sync"] = run_outbox.sync_state(event.get("sync"))
    return event


def list_event_files(outbox: str | Path) -> list[Path]:
    return _outbox.list_event_files(outbox)


def outbox_status(outbox: str | Path) -> JsonObject:
    return run_outbox.outbox_status(outbox, read_event)


def parse_sbatch_job(output: str, *, fallback_cluster: str | None = None) -> SbatchJob | None:
    # A submission wrapper can print a banner before sbatch answers. Prefer
    # the confirmation anywhere in the output over a bare --parsable line.
    job = r"[0-9]+(?:_[0-9]+)?(?:;[A-Za-z0-9_.-]+)?"
    submitted = re.search(rf"Submitted batch job[ \t]+({job})(?=\s|$)", output)
    if submitted:
        return _job_from_token(submitted.group(1), fallback_cluster=fallback_cluster)
    # A cluster-qualified or array job is more specific than a numeric
    # banner. Keep the first bare number only as a fallback.
    bare = None
    for line in output.splitlines():
        token = line.strip()
        if re.fullmatch(job, token):
            if ";" in token or "_" in token:
                return _job_from_token(token, fallback_cluster=fallback_cluster)
            bare = bare or token
    return _job_from_token(bare, fallback_cluster=fallback_cluster) if bare else None


def run_submit_command(
    config: HpcConfig,
    command: Sequence[str],
    *,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    summary: str | None = None,
    cwd: str | Path | None = None,
) -> JsonObject:
    resolved_command = [str(part) for part in command]
    if not resolved_command or not resolved_command[0].strip():
        raise LTValidationError("lt hpc submit requires a command after '--'.")
    # Fail on a bad LAB_TRACKER_GIT_TIMEOUT_SECONDS before submitting: raising
    # after the scheduler accepted the job would lose the job's record.
    git_timeout_seconds()
    run_id = new_run_id()
    outbox = config.outbox_path()
    submit_dir = Path(cwd).expanduser().resolve() if cwd else Path.cwd()
    # The code the job will run is the code submitted now: take its tree before
    # sbatch (and before any slurm-<job>.out exists); begin/finish reuse it.
    submitted_tree = worktree_source(submit_dir, exclude=job_output_files(submit_dir))
    env = {
        **os.environ,
        "LAB_TRACKER_HPC_RUN_ID": run_id,
        "LAB_TRACKER_HPC_OUTBOX": str(outbox),
    }
    if config.config_path is not None:
        env["LAB_TRACKER_HPC_CONFIG"] = str(config.config_path)
    result = subprocess.run(
        resolved_command,
        check=False,
        capture_output=True,
        text=True,
        # The scheduler may have accepted the job before an undecodable warning.
        errors="replace",
        cwd=str(Path(cwd).expanduser().resolve()) if cwd else None,
        env=env,
    )
    sbatch_output = "\n".join([result.stdout, result.stderr])
    parsed_job = parse_sbatch_job(sbatch_output, fallback_cluster=config.cluster)
    printed_job = parse_sbatch_job(sbatch_output, fallback_cluster=None)
    scheduler: JsonObject = {
        "state": "submitted" if result.returncode == 0 else "submit_failed",
        "exit_code": result.returncode,
    }
    if parsed_job is not None:
        scheduler["job_id"] = parsed_job.job_id
        if parsed_job.array_task_id:
            scheduler["array_task_id"] = parsed_job.array_task_id
        if parsed_job.cluster:
            scheduler["cluster"] = parsed_job.cluster
    event = make_event(
        config,
        event_type="submit",
        run_id=run_id,
        project_id=project_id,
        question_id=question_id,
        dataset_ids=dataset_ids,
        tags=tags,
        command=resolved_command,
        cwd=cwd,
        scheduler=scheduler,
        source=submitted_tree,
        summary=summary or f"Submitted HPC run {run_id}.",
        log_excerpt=_join_log_excerpt(result.stdout, result.stderr),
    )
    path = write_event(event, outbox)
    payload: JsonObject = {
        "command": "hpc-submit",
        "run_id": run_id,
        "job_id": parsed_job.job_id if parsed_job else None,
        "array_task_id": parsed_job.array_task_id if parsed_job else None,
        "cluster": parsed_job.cluster if parsed_job and parsed_job.cluster else config.cluster,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "event_path": str(path),
        "outbox": str(outbox),
    }
    if result.returncode == 0 and parsed_job is not None:
        # The submit event above is already durable; a manifest that cannot be
        # written only costs --export=NONE jobs their run link, never the job.
        try:
            payload["run_manifest"] = str(
                write_submit_manifest(
                    config,
                    submit_dir=submit_dir,
                    run_id=run_id,
                    job_id=parsed_job.job_id,
                    sbatch_cluster=printed_job.cluster if printed_job else None,
                    outbox=outbox,
                    project_id=project_id,
                    question_id=question_id,
                    dataset_ids=dataset_ids,
                    tags=tags,
                    submit_event_id=str(event["event_id"]),
                    worktree=submitted_tree,
                )
            )
        except OSError as exc:
            payload["run_manifest_error"] = str(exc)
            print(
                f"lab-tracker: warning: could not record run {run_id} in the submit "
                f"directory ({exc}); jobs started with --export=NONE and the Slurm "
                "epilog will not find it.",
                file=sys.stderr,
            )
    return payload


def submit_manifest_path(submit_dir: str | Path, job_id: str, cluster: str | None = None) -> Path:
    """Where ``lt hpc submit`` records job ``job_id``'s run under ``submit_dir``."""

    suffix = f".{run_outbox.safe_path_part(cluster)}" if cluster else ""
    name = f"job-{run_outbox.safe_path_part(job_id)}{suffix}.json"
    return Path(submit_dir).expanduser() / SUBMIT_MANIFEST_DIR / name


def write_submit_manifest(
    config: HpcConfig,
    *,
    submit_dir: Path,
    run_id: str,
    job_id: str,
    sbatch_cluster: str | None,
    outbox: Path,
    project_id: str | None,
    question_id: str | None,
    dataset_ids: Sequence[str] | None,
    tags: Sequence[str] | None,
    submit_event_id: str,
    worktree: Mapping[str, Any] | None = None,
) -> Path:
    """Record a submitted job's run in its submit directory; return the file.

    Keep the submission's configured project and question separate from
    explicit choices. A later config change cannot move a job or turn a
    default into an explicit choice. ``worktree``
    (``git_worktree_tree`` or its ``_error``) is the tree taken before sbatch,
    which the job's begin/finish events reuse.
    """

    path = submit_manifest_path(submit_dir, job_id, sbatch_cluster)
    manifest: JsonObject = {
        "version": SUBMIT_MANIFEST_VERSION,
        "kind": SUBMIT_MANIFEST_KIND,
        "run_id": run_id,
        "job_id": job_id,
        "cluster": config.cluster,
        "scheduler": config.scheduler,
        "outbox": str(outbox),
        "submit_dir": str(Path(submit_dir).resolve()),
        "submitted_at": utc_now(),
        "submit_event_id": submit_event_id,
        "configured_project_id": config.project_id,
        "default_question_id": config.default_question_id,
        "dataset_ids": [str(item) for item in dataset_ids or [] if str(item).strip()],
        "tags": [str(item) for item in tags or [] if str(item).strip()],
    }
    optional = {
        "config": str(config.config_path) if config.config_path else None,
        "sbatch_cluster": sbatch_cluster,
        "project_id": optional_str(project_id),
        "question_id": optional_str(question_id),
        "lt_command": _lt_command_path(),
        **{
            key: optional_str((worktree or {}).get(key))
            for key in ("git_worktree_tree", "git_worktree_tree_error")
        },
    }
    manifest.update({key: value for key, value in optional.items() if value})
    path.parent.mkdir(parents=True, exist_ok=True)
    _outbox.write_json_atomic(path, manifest)
    return path


def find_submit_manifest(environ: Mapping[str, str] | None = None) -> JsonObject | None:
    """The submit manifest of the Slurm job described by ``environ``, or ``None``.

    Uses only variables Slurm sets in every job and task epilog, even under
    ``--export=NONE``: ``SLURM_ARRAY_JOB_ID`` (array tasks) or ``SLURM_JOB_ID``,
    ``SLURM_SUBMIT_DIR`` (or ``SLURM_JOB_WORK_DIR``) and ``SLURM_CLUSTER_NAME``.
    Never raises: an unreadable manifest is treated as absent.
    """

    env = os.environ if environ is None else environ
    job_id = (env.get("SLURM_ARRAY_JOB_ID") or env.get("SLURM_JOB_ID") or "").strip()
    if not job_id:
        return None
    cluster = (env.get("SLURM_CLUSTER_NAME") or "").strip() or None
    directories: list[str] = []
    for key in ("SLURM_SUBMIT_DIR", "SLURM_JOB_WORK_DIR"):
        value = (env.get(key) or "").strip()
        if value and value not in directories:
            directories.append(value)
    for directory in directories:
        candidates = [submit_manifest_path(directory, job_id, cluster)] if cluster else []
        candidates.append(submit_manifest_path(directory, job_id))
        for path in candidates:
            manifest = _read_submit_manifest(path)
            if manifest is not None and str(manifest.get("job_id")) == job_id:
                manifest["manifest_path"] = str(path)
                return manifest
    return None


def _read_submit_manifest(path: Path) -> JsonObject | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != SUBMIT_MANIFEST_KIND:
        return None
    if not optional_str(payload.get("run_id")):
        return None
    return payload


def _lt_command_path() -> str | None:
    """The ``lt`` executable of this client, so a TaskEpilog can call the same one."""

    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 is not None and argv0.name in {"lt", "lt.exe"}:
        try:
            return str(argv0.resolve())
        except OSError:
            pass
    sibling = Path(sys.executable).parent / ("lt.exe" if os.name == "nt" else "lt")
    if sibling.exists():
        return str(sibling)
    return shutil.which("lt")


def event_from_manifest(
    config: HpcConfig,
    manifest_path: str | Path,
    *,
    root: Path | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
) -> JsonObject:
    # A scan must open the path it listed, even if a folder becomes a link.
    path = Path(manifest_path).expanduser()
    path = path.resolve() if root is None else path.absolute()
    fields = _manifest_fields(config, path, project_id=project_id, root=root)
    fields.update(
        run_id=fields["run_id"] or path.parent.name,
        project_id=project_id or fields["project_id"],
        question_id=question_id or fields["question_id"],
        dataset_ids=dataset_ids or fields["dataset_ids"],
        tags=tags or fields["tags"],
    )
    return make_event(config, **fields)


def _manifest_fields(
    config: HpcConfig, path: Path, *, project_id: str | None, root: Path | None = None
) -> JsonObject:
    """Read the manifest before applying project or question defaults."""

    try:
        with path.open("rb") if root is None else open_regular_file_within(root, path) as handle:
            raw = handle.read()
            modified = os.fstat(handle.fileno()).st_mtime
        payload = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise LTValidationError(f"HPC manifest is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise LTValidationError(f"HPC manifest must be a JSON object: {path}")
    content_hash = hashlib.sha256(raw).hexdigest()
    observed = (
        optional_str(payload.get("observed_at"))
        or datetime.fromtimestamp(modified, timezone.utc).isoformat()
    )
    scheduler = json_mapping(payload.get("scheduler") or {})
    # Shell-generated manifests can quote the numeric exit status.
    code = scheduler.get("exit_code")
    if isinstance(code, str) and code.strip().isdecimal():
        scheduler["exit_code"] = int(code)
    event_id = optional_str(payload.get("event_id")) or f"watch-{content_hash[:16]}"
    if not optional_str(payload.get("run_id")) and not optional_str(payload.get("event_id")):
        # Keep the folder name as the displayed run ID. Scope its event to the
        # full source path, except when resuming this same pre-upgrade capture.
        legacy = event_path(
            {
                "project_id": project_id
                or optional_str(payload.get("project_id"))
                or config.project_id,
                "run_id": path.parent.name,
                "event_type": str(payload.get("event_type") or "finish"),
                "event_id": event_id,
                "scheduler": {"cluster": scheduler.get("cluster", config.cluster)},
            },
            config.outbox_path(),
        )
        same_source = False
        if legacy.is_file():
            with suppress(OSError, ValueError, TypeError, LTValidationError):
                same_source = read_event(legacy)["source"].get("manifest_uri") == path.as_uri()
        if not same_source:
            event_id += "-" + hashlib.sha256(path.as_uri().encode("utf-8")).hexdigest()[:16]
    source = json_mapping(payload.get("source") or {})
    source.update(
        {
            "manifest_uri": path.as_uri(),
            "manifest_content_hash": content_hash,
        }
    )
    return {
        "event_type": str(payload.get("event_type") or "finish"),
        "run_id": optional_str(payload.get("run_id")),
        "event_id": event_id,
        "observed_at": observed,
        "project_id": optional_str(payload.get("project_id")),
        "question_id": optional_str(payload.get("question_id")),
        "dataset_ids": string_list(payload.get("dataset_ids")),
        "tags": string_list(payload.get("tags")),
        "command": string_list(payload.get("command")),
        "cwd": optional_str(payload.get("cwd")) or str(path.parent),
        "scheduler": scheduler,
        "source": source,
        "artifacts": payload.get("artifacts") or [],
        "metrics": json_mapping(payload.get("metrics") or {}),
        "log_excerpt": optional_str(payload.get("log_excerpt")),
        "summary": optional_str(payload.get("summary")),
    }


def watch_manifests(
    config: HpcConfig,
    *,
    root: str | Path,
    pattern: str = DEFAULT_MANIFEST_PATTERN,
    limit: int | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    dry_run: bool = False,
) -> JsonObject:
    resolved_root = Path(root).expanduser().resolve()
    if not resolved_root.is_dir():
        raise LTValidationError(f"watch root is not an existing directory: {resolved_root}")
    manifests = sorted(
        path for path in resolved_root.rglob(pattern) if not is_link(path) and path.is_file()
    )
    discovered: list[JsonObject] = []
    errors: list[JsonObject] = []
    for manifest in manifests:
        if limit is not None and len(discovered) >= limit:
            break
        try:
            event = event_from_manifest(
                config,
                manifest,
                root=resolved_root,
                project_id=project_id,
                question_id=question_id,
                dataset_ids=dataset_ids,
                tags=tags,
            )
            target_path = event_path(event, config.outbox_path())
            already_present = target_path.exists()
            if already_present and limit is not None:
                continue
            if not dry_run:
                target_path = write_event(event, config.outbox_path())
            discovered.append(
                {
                    "manifest": str(manifest),
                    "event_path": str(target_path),
                    "run_id": event["run_id"],
                    "event_type": event["event_type"],
                    "already_present": already_present,
                }
            )
        except Exception as exc:  # noqa: BLE001 - report every bad manifest in the batch.
            errors.append({"manifest": str(manifest), "error": str(exc)})
    return {
        "command": "hpc-watch",
        "root": str(resolved_root),
        "pattern": pattern,
        "dry_run": dry_run,
        "matched": len(manifests),
        "imported": discovered,
        "errors": errors,
    }


def sync_outbox(
    client: LabTracker,
    config: HpcConfig,
    *,
    dry_run: bool = False,
    request_draft: bool = False,
    limit: int | None = None,
) -> JsonObject:
    return sync_outbox_path(
        client,
        config.outbox_path(),
        dry_run=dry_run,
        request_draft=request_draft,
        limit=limit,
    )


def sync_outbox_path(
    client: LabTracker,
    outbox: Path,
    *,
    dry_run: bool = False,
    request_draft: bool = False,
    limit: int | None = None,
) -> JsonObject:
    """Drain the HPC outbox at ``outbox`` (no config needed; see ``lt outbox``)."""

    sync = run_outbox.RunSync(client, dry_run=dry_run, request_draft=request_draft)
    return sync.drain(
        outbox,
        command="hpc-sync",
        read_event=read_event,
        limit=limit,
        process=lambda path, event: _sync_event(sync, path, event),
    )


def begin_event(
    config: HpcConfig,
    *,
    run_id: str | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    summary: str | None = None,
) -> tuple[JsonObject, Path]:
    run_id, job_manifest = _job_run(run_id)
    config, submitted = _submission_context(config, job_manifest, project_id)
    outbox = _event_outbox(config, job_manifest)
    worktree = _job_worktree_source(
        run_id or os.getenv("LAB_TRACKER_HPC_RUN_ID"),
        cwd=Path.cwd(),
        outbox=outbox,
        job_manifest=job_manifest,
    )
    event = make_event(
        config,
        event_type="begin",
        run_id=run_id,
        project_id=project_id or optional_str(submitted.get("project_id")),
        question_id=question_id or optional_str(submitted.get("question_id")),
        dataset_ids=dataset_ids or string_list(submitted.get("dataset_ids")),
        tags=tags or string_list(submitted.get("tags")),
        summary=summary,
        scheduler={
            "job_id": os.getenv("SLURM_JOB_ID"),
            "array_task_id": os.getenv("SLURM_ARRAY_TASK_ID"),
            "state": "running",
        },
        source=worktree,
    )
    path = write_event(event, outbox)
    return event, path


def finish_event(
    config: HpcConfig,
    *,
    run_id: str | None = None,
    exit_code: int | None = None,
    state: str | None = None,
    manifest: str | Path | None = None,
    logs: Sequence[str | Path] | None = None,
    artifacts: Sequence[str] | None = None,
    metrics: Sequence[str] | None = None,
    project_id: str | None = None,
    question_id: str | None = None,
    dataset_ids: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    summary: str | None = None,
    event_id: str | None = None,
    cwd: str | Path | None = None,
    outbox: Path | None = None,
    scheduler_extra: Mapping[str, Any] | None = None,
) -> tuple[JsonObject, Path]:
    """Write a ``finish`` event; ``lt hpc finish`` and ``lt hpc epilog`` both land here.

    The run id is ``run_id``, else ``LAB_TRACKER_HPC_RUN_ID``, else the
    ``manifest``'s, else the run the job's submit manifest names (see
    :func:`find_submit_manifest`), so a job started with ``--export=NONE``
    still finishes the run it was submitted as.
    """

    manifest_path = Path(manifest).expanduser().resolve() if manifest is not None else None
    manifest_payload = (
        _manifest_fields(config, manifest_path, project_id=project_id) if manifest_path else {}
    )
    run_id, job_manifest = _job_run(
        run_id
        or os.getenv("LAB_TRACKER_HPC_RUN_ID")
        or optional_str(manifest_payload.get("run_id"))
    )
    if not run_id and manifest_path is not None:
        run_id = manifest_path.parent.name
    project_id = project_id or optional_str(manifest_payload.get("project_id"))
    config, submitted = _submission_context(config, job_manifest, project_id)
    scheduler = json_mapping(manifest_payload.get("scheduler") or {})
    task = optional_str(os.getenv("SLURM_ARRAY_TASK_ID"))
    if not event_id and manifest_path:
        event_id = optional_str(manifest_payload.get("event_id"))
        # A common manifest can supply the same ID to every task of a run.
        # A task-specific manifest already has its own ID, shared with watch.
        if task and task != str(scheduler.get("array_task_id")):
            event_id = f"{event_id}-task-{task}"
    if exit_code is None:
        exit_code = scheduler.get("exit_code")
    scheduler.update(
        {
            "job_id": os.getenv("SLURM_JOB_ID") or scheduler.get("job_id"),
            "array_task_id": task or scheduler.get("array_task_id"),
            "state": state or scheduler.get("state") or _state_from_exit_code(exit_code),
            "exit_code": exit_code,
        }
    )
    scheduler.update({str(key): value for key, value in (scheduler_extra or {}).items() if value})
    merged_artifacts = list(manifest_payload.get("artifacts") or [])
    merged_artifacts.extend(_artifact_from_uri(uri) for uri in artifacts or [])
    cwd = cwd or optional_str(manifest_payload.get("cwd")) or Path.cwd()
    target_outbox = outbox or _event_outbox(config, job_manifest)
    manifest_source = json_mapping(manifest_payload.get("source") or {})
    worktree: JsonObject = {}
    if not manifest_source.get("git_worktree_tree"):
        worktree = _job_worktree_source(
            run_id or os.getenv("LAB_TRACKER_HPC_RUN_ID"),
            cwd=cwd,
            outbox=target_outbox,
            job_manifest=job_manifest,
            logs=list(logs or []),
        )
    event = make_event(
        config,
        event_type="finish",
        run_id=run_id,
        event_id=event_id,
        observed_at=optional_str(manifest_payload.get("observed_at")),
        project_id=project_id or optional_str(submitted.get("project_id")),
        question_id=(
            question_id
            or optional_str(manifest_payload.get("question_id"))
            or optional_str(submitted.get("question_id"))
        ),
        dataset_ids=dataset_ids
        or string_list(manifest_payload.get("dataset_ids") or submitted.get("dataset_ids")),
        tags=tags or string_list(manifest_payload.get("tags") or submitted.get("tags")),
        command=string_list(manifest_payload.get("command")),
        cwd=cwd,
        scheduler=scheduler,
        # A manifest that recorded its own worktree tree keeps it; otherwise
        # the tree submitted with the job, else one without the job's output.
        source={**worktree, **manifest_source},
        artifacts=merged_artifacts,
        metrics={**json_mapping(manifest_payload.get("metrics") or {}), **_metrics(metrics)},
        log_excerpt=_join_log_excerpt(
            optional_str(manifest_payload.get("log_excerpt")) or "",
            _read_log_excerpt(logs or []),
        ),
        summary=summary or optional_str(manifest_payload.get("summary")),
    )
    path = write_event(event, target_outbox)
    return event, path


def epilog_finish(
    *,
    exit_code: int | None = None,
    logs: Sequence[str | Path] | None = None,
    config_path: str | Path | None = None,
) -> JsonObject:
    """Finish the current Slurm job's ``lt hpc submit`` run from an epilog.

    Reads only Slurm's own environment (``SLURM_JOB_ID``, ``SLURM_SUBMIT_DIR``,
    array ids, and ``SLURM_JOB_EXIT_CODE``/``SLURM_JOB_EXIT_CODE2`` where the
    epilog type provides them) plus the job's submit manifest, then writes the
    same ``finish`` event ``lt hpc finish`` would, with the submit's declared
    question, datasets and tags. Idempotent: a run (or array task) that already
    has a finish event -- because the job called ``lt hpc finish`` itself, or
    an earlier task epilog ran -- is left alone. Without a job, a manifest, or
    with ``LAB_TRACKER_HPC_EPILOG_ENABLED=0`` it writes nothing.
    """

    base: JsonObject = {"command": "hpc-epilog"}
    if os.getenv(EPILOG_ENABLED_ENV, "").strip().lower() in _OFF_VALUES:
        return {**base, "action": "disabled"}
    job_id = optional_str(os.getenv("SLURM_JOB_ID"))
    if job_id is None:
        return {**base, "action": "not_in_job"}
    job_manifest = find_submit_manifest()
    if job_manifest is None:
        return {**base, "action": "no_run", "job_id": job_id}
    config = load_config(config_path=config_path or optional_str(job_manifest.get("config")))
    run_id = str(job_manifest["run_id"])
    array_task_id = optional_str(os.getenv("SLURM_ARRAY_TASK_ID"))
    outbox = _event_outbox(config, job_manifest)
    result: JsonObject = {**base, "run_id": run_id, "job_id": job_id, "outbox": str(outbox)}
    if array_task_id:
        result["array_task_id"] = array_task_id
    submitted_config, _ = _submission_context(config, job_manifest, None)
    existing = find_finish_event(
        outbox,
        run_id=run_id,
        array_task_id=array_task_id,
        project_id=optional_str(job_manifest.get("project_id")) or submitted_config.project_id,
        cluster=submitted_config.cluster,
    )
    if existing is not None:
        return {**result, "action": "already_finished", "event_path": str(existing)}
    resolved_exit = exit_code if exit_code is not None else slurm_exit_code(os.environ)
    submit_dir = Path(str(job_manifest.get("submit_dir") or os.getenv("SLURM_SUBMIT_DIR")))
    event, path = finish_event(
        config,
        run_id=run_id,
        exit_code=resolved_exit,
        state=None if resolved_exit is not None else "ended",
        logs=list(logs or []) or _default_job_logs(submit_dir, job_id, array_task_id),
        project_id=optional_str(job_manifest.get("project_id")),
        question_id=optional_str(job_manifest.get("question_id")),
        dataset_ids=string_list(job_manifest.get("dataset_ids")),
        tags=string_list(job_manifest.get("tags")),
        summary=_epilog_summary(job_id, array_task_id, resolved_exit),
        event_id="epilog-" + _epilog_digest(run_id, job_id, array_task_id),
        cwd=submit_dir,
        outbox=outbox,
        scheduler_extra={
            "finish_source": "epilog",
            "epilog_context": optional_str(os.getenv("SLURM_SCRIPT_CONTEXT")),
        },
    )
    return {
        **result,
        "action": "finished",
        "exit_code": resolved_exit,
        "state": event["scheduler"].get("state"),
        "event_path": str(path),
    }


def find_finish_event(
    outbox: str | Path,
    *,
    run_id: str,
    array_task_id: str | None,
    project_id: str | None = None,
    cluster: str | None = None,
) -> Path | None:
    """Find a prior finish for the same run and task in a shared outbox."""

    prefix = f"{run_outbox.safe_path_part(run_id)}.finish."
    for path in sorted(Path(outbox).expanduser().glob(f"{prefix}*.json")):
        try:
            event = read_event(path)
        except Exception:  # noqa: BLE001 - an unreadable event is not a finish record.
            continue
        if event["run_id"] != run_id:
            continue
        if project_id is not None and event["project_id"] != project_id:
            continue
        if cluster is not None and event["scheduler"].get("cluster") != cluster:
            continue
        if optional_str(event["scheduler"].get("array_task_id")) == array_task_id:
            return path
    return None


def slurm_exit_code(environ: Mapping[str, str]) -> int | None:
    """The job's exit code from ``SLURM_JOB_EXIT_CODE2``/``SLURM_JOB_EXIT_CODE``.

    ``SLURM_JOB_EXIT_CODE2`` is ``<exit>:<signal>``; ``SLURM_JOB_EXIT_CODE`` is
    a ``wait(2)`` status. A signal maps to ``128 + signal`` like a shell does.
    Slurm sets these only for its privileged epilogs (EpilogSlurmctld and, on
    recent releases, the node Epilog), never for a TaskEpilog: ``None`` then.
    """

    code2 = (environ.get("SLURM_JOB_EXIT_CODE2") or "").strip()
    if code2:
        exit_text, _separator, signal_text = code2.partition(":")
        try:
            code = int(exit_text or 0)
            signal = int(signal_text or 0)
        except ValueError:
            pass
        else:
            return 128 + signal if signal else code
    raw = (environ.get("SLURM_JOB_EXIT_CODE") or "").strip()
    if raw:
        try:
            status = int(raw)
        except ValueError:
            return None
        signal = status & 0x7F
        return 128 + signal if signal else (status >> 8) & 0xFF
    return None


def _job_run(run_id: str | None) -> tuple[str | None, JsonObject | None]:
    """``run_id`` as given or from the environment, else the job's submit manifest."""

    # An explicit run still needs its submit context when the IDs match.
    run_id = run_id or optional_str(os.getenv("LAB_TRACKER_HPC_RUN_ID"))
    job_manifest = find_submit_manifest()
    if job_manifest is None or (run_id and run_id != job_manifest["run_id"]):
        return run_id, None
    return str(job_manifest["run_id"]), job_manifest


def _submission_context(
    config: HpcConfig, job: JsonObject | None, project_id: str | None
) -> tuple[HpcConfig, JsonObject]:
    """Use the job's original defaults and targets unless directed to a different project."""

    if not job:
        return config, {}
    # Older manifests only recorded explicit project and question flags.
    configured = optional_str(job.get("configured_project_id"))
    submitted_project = optional_str(job.get("project_id")) or configured or config.project_id
    if project_id and project_id != submitted_project:
        return config, {}
    config = replace(
        config,
        cluster=optional_str(job.get("sbatch_cluster"))
        or optional_str(job.get("cluster"))
        or config.cluster,
        scheduler=optional_str(job.get("scheduler")) or config.scheduler,
        project_id=configured or config.project_id,
        default_question_id=(
            optional_str(job.get("default_question_id"))
            if configured
            else config.default_question_id
        ),
    )
    return config, job


def _event_outbox(config: HpcConfig, job_manifest: Mapping[str, Any] | None) -> Path:
    """The submit's outbox for a run found through its manifest, else the config's.

    ``lt hpc submit`` resolved the outbox with the submitting shell's
    ``LAB_TRACKER_HPC_OUTBOX``, which a ``--export=NONE`` job does not see.
    """

    recorded = optional_str(job_manifest.get("outbox")) if job_manifest else None
    if recorded is None or os.getenv("LAB_TRACKER_HPC_OUTBOX"):
        return config.outbox_path()
    manifest_config = optional_str(job_manifest.get("config")) if job_manifest else None
    if (
        manifest_config
        and config.config_path is not None
        and Path(manifest_config).expanduser().resolve() != config.config_path.resolve()
    ):
        return config.outbox_path()
    return Path(recorded).expanduser()


def _default_job_logs(submit_dir: Path, job_id: str, array_task_id: str | None) -> list[Path]:
    """Slurm's default output file for the job, when it exists in the submit directory."""

    array_job_id = optional_str(os.getenv("SLURM_ARRAY_JOB_ID"))
    name = (
        f"slurm-{array_job_id}_{array_task_id}.out"
        if array_job_id and array_task_id
        else f"slurm-{job_id}.out"
    )
    candidate = submit_dir / name
    return [candidate] if candidate.is_file() else []


def _epilog_summary(job_id: str, array_task_id: str | None, exit_code: int | None) -> str:
    task = f" array task {array_task_id}" if array_task_id else ""
    outcome = (
        f"exited with code {exit_code}"
        if exit_code is not None
        else "ended (a TaskEpilog does not receive the job's exit code)"
    )
    return f"Slurm job {job_id}{task} {outcome}; finish recorded by lt hpc epilog."


def _epilog_digest(run_id: str, job_id: str, array_task_id: str | None) -> str:
    seed = "\0".join((run_id, job_id, array_task_id or ""))
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def git_context(cwd: str | Path | None = None) -> JsonObject:
    root = Path(cwd or Path.cwd()).expanduser()
    head = git_head_commit(root)
    return {
        **head_commit_fields(head),
        **dirty_state_fields(git_dirty_state(root, head=head)),
    }


def worktree_source(cwd: str | Path, *, exclude: Sequence[str | Path] = ()) -> JsonObject:
    """Event ``source`` keys naming a working-copy tree (``exclude`` left out).

    ``git_worktree_tree`` identifies the exact code a job ran even when it was
    never committed; ``git_worktree_tree_error`` says why it is unknown.
    Outside a checkout there is nothing to record.
    """

    tree = worktree_tree_id(Path(cwd).expanduser(), exclude=exclude)
    return dict(tree.as_fields("git_worktree_tree"))


def job_output_files(*directories: str | Path, logs: Sequence[str | Path] = ()) -> list[Path]:
    """A job's own output: ``logs`` plus Slurm's ``slurm-*.out`` in ``directories``.

    These grow while the job runs, so they are never part of the code a
    worktree tree identifies.
    """

    found: list[Path] = [Path(item).expanduser() for item in logs]
    for directory in directories:
        with suppress(OSError):
            found.extend(sorted(Path(directory).expanduser().glob("slurm-*.out"))[:_MAX_JOB_LOGS])
    return found


def submitted_worktree_source(
    run_id: str | None,
    *,
    outbox: Path,
    job_manifest: Mapping[str, Any] | None = None,
) -> JsonObject:
    """The worktree tree ``lt hpc submit`` recorded for ``run_id`` before sbatch, or ``{}``.

    The job's code is the code that was submitted: the tree is taken from the
    job's submit manifest (``job_manifest`` or the one Slurm's environment
    names), else from the run's ``submit`` event in ``outbox``. Only a tree is
    reused; a submit that could not compute one leaves the job to try.
    """

    if not run_id:
        return {}
    manifest = job_manifest if job_manifest is not None else find_submit_manifest()
    if manifest and str(manifest.get("run_id") or "") == run_id:
        tree = optional_str(manifest.get("git_worktree_tree"))
        if tree:
            return {"git_worktree_tree": tree}
    with suppress(OSError):
        for path in sorted(Path(outbox).glob(f"{run_outbox.safe_path_part(run_id)}.submit.*.json")):
            try:
                event = read_event(path)
            except Exception:  # noqa: BLE001 - an unreadable event names no tree.
                continue
            tree = optional_str(event["source"].get("git_worktree_tree"))
            if event["run_id"] == run_id and tree:
                return {"git_worktree_tree": tree}
    return {}


def _job_worktree_source(
    run_id: str | None,
    *,
    cwd: str | Path,
    outbox: Path,
    job_manifest: Mapping[str, Any] | None,
    logs: Sequence[str | Path] = (),
) -> JsonObject:
    """The submitted tree for a begin/finish event, else one computed without job output."""

    submitted = submitted_worktree_source(run_id, outbox=outbox, job_manifest=job_manifest)
    if submitted:
        return submitted
    directories = [cwd]
    submit_dir = optional_str(os.getenv("SLURM_SUBMIT_DIR"))
    if submit_dir:
        directories.append(submit_dir)
    return worktree_source(cwd, exclude=job_output_files(*directories, logs=logs))


def _sync_event(sync: run_outbox.RunSync, path: Path, event: JsonObject) -> HpcSyncResult:
    identity = event_source_external_id(event)
    return sync.sync_note(
        path,
        event,
        evidence=render_event_note(event),
        source_external_id=identity,
        capture_id=run_outbox.client_capture_id(identity),
        metadata_builder=event_metadata,
    )


def render_event_note(event: Mapping[str, Any]) -> str:
    payload = validate_event(dict(event))
    scheduler = payload["scheduler"]
    source = payload["source"]
    lines = [
        f"# HPC run {payload['run_id']} {payload['event_type']}",
        "",
        payload["summary"] or _default_summary(payload["event_type"], payload["run_id"]),
        "",
        "## Execution",
        f"- Cluster: {scheduler.get('cluster') or 'unknown'}",
        f"- Scheduler: {scheduler.get('kind') or 'unknown'}",
    ]
    for label, key in (
        ("Job ID", "job_id"),
        ("Array task ID", "array_task_id"),
        ("State", "state"),
        ("Exit code", "exit_code"),
    ):
        if scheduler.get(key) is not None:
            lines.append(f"- {label}: {scheduler[key]}")
    if payload["command"]:
        lines.append(f"- Command: `{shlex.join(payload['command'])}`")
    if payload["cwd"]:
        lines.append(f"- Working directory: `{payload['cwd']}`")
    if source.get("git_commit"):
        lines.append(f"- Git commit: `{source['git_commit']}`")
        lines.append(f"- Git dirty: {dirty_label(source)}")
    if source.get("git_worktree_tree"):
        lines.append(f"- Git worktree tree: `{source['git_worktree_tree']}`")
    run_outbox.append_context(lines, payload)
    if payload["metrics"]:
        lines.extend(["", "## Metrics"])
        for key, value in sorted(payload["metrics"].items()):
            lines.append(f"- {key}: {value}")
    if payload["log_excerpt"]:
        lines.extend(["", "## Log Excerpt", "```text", payload["log_excerpt"].strip(), "```"])
    lines.extend(
        [
            "",
            "## Lab Tracker Capture",
            f"- Event ID: `{payload['event_id']}`",
            f"- Observed at: {payload['observed_at']}",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def event_metadata(
    event: Mapping[str, Any],
    *,
    source_uri: str,
    source_external_id: str,
    content_hash: str,
) -> dict[str, NoteMetadataScalar]:
    payload = validate_event(dict(event))
    scheduler = payload["scheduler"]
    source = payload["source"]
    metadata: dict[str, NoteMetadataScalar] = {
        "hpc_run_id": payload["run_id"],
        "hpc_event_id": payload["event_id"],
        "hpc_event_type": payload["event_type"],
        "hpc_project_id": payload["project_id"],
        "hpc_cluster": str(scheduler.get("cluster") or ""),
        "hpc_scheduler": str(scheduler.get("kind") or ""),
        "hpc_artifact_count": len(payload["artifacts"]),
    }
    for key in ("question_id",):
        if payload.get(key):
            metadata[f"hpc_{key}"] = str(payload[key])
    if payload["dataset_ids"]:
        metadata["hpc_dataset_ids"] = ",".join(payload["dataset_ids"])
    declared_target_source = declared_target_source_for(
        question_id=payload.get("question_id"),
        question_id_source=payload.get("question_id_source"),
        dataset_ids=payload["dataset_ids"],
    )
    if declared_target_source:
        metadata[DECLARED_TARGET_SOURCE_KEY] = declared_target_source
    if payload["tags"]:
        metadata["hpc_tags"] = ",".join(payload["tags"])
    for key in ("job_id", "array_task_id", "state", "exit_code"):
        if scheduler.get(key) is not None:
            metadata[f"hpc_{key}"] = scheduler[key]
    if source.get("git_commit"):
        metadata["hpc_git_commit"] = str(source["git_commit"])
        metadata.update(dirty_metadata(source, "hpc_"))
    elif source.get("git_commit_error"):
        metadata["hpc_git_commit_error"] = str(source["git_commit_error"])
    if source.get("git_worktree_tree"):
        metadata["hpc_git_worktree_tree"] = str(source["git_worktree_tree"])
    elif source.get("git_worktree_tree_error"):
        metadata["hpc_git_worktree_tree_error"] = str(source["git_worktree_tree_error"])
    host = payload["host"]
    for key in CAPTURE_HOST_METADATA_KEYS:
        if host.get(key):
            metadata[key] = str(host[key])
    return build_evidence_metadata(
        source_provider=HPC_EVIDENCE_PROVIDER,
        source_uri=source_uri,
        source_external_id=source_external_id,
        content_hash=content_hash,
        capture_kind="hpc_run_event",
        adapter=HPC_EVIDENCE_ADAPTER,
        title=f"HPC {payload['event_type']} {payload['run_id']}",
        observed_at=str(payload["observed_at"]),
        metadata=metadata,
    )


def event_source_external_id(event: Mapping[str, Any]) -> str:
    payload = validate_event(dict(event))
    cluster = str(payload["scheduler"].get("cluster") or "cluster")
    return f"hpc:{cluster}:{payload['run_id']}:{payload['event_type']}:{payload['event_id']}"


def _job_from_token(token: str, *, fallback_cluster: str | None) -> SbatchJob:
    job_token, separator, cluster = token.partition(";")
    task_id = None
    if "_" in job_token:
        job_token, task_id = job_token.split("_", 1)
    return SbatchJob(
        job_id=job_token,
        array_task_id=task_id,
        cluster=cluster if separator else fallback_cluster,
    )


def _artifact_from_uri(uri: str) -> JsonObject:
    cleaned = non_empty(uri, "artifact uri")
    return {
        "uri": cleaned,
        "kind": "file",
        "title": Path(cleaned).name or cleaned,
        "summary": "",
    }


def _metrics(items: Sequence[str] | None) -> JsonObject:
    parsed: JsonObject = {}
    for item in items or []:
        key, separator, value = str(item).partition("=")
        if not separator:
            raise LTValidationError(f"Metric {item!r} must use key=value.")
        parsed[non_empty(key, "metric key")] = _metric_value(value)
    return parsed


def _metric_value(value: str) -> str | int | float | bool:
    cleaned = value.strip()
    if cleaned.lower() in {"true", "false"}:
        return cleaned.lower() == "true"
    try:
        return int(cleaned)
    except ValueError:
        pass
    try:
        return float(cleaned)
    except ValueError:
        return cleaned


# Extra characters read before a log tail is redacted, so a secret split by the
# read offset is dropped whole instead of surviving without its prefix.
LOG_REDACTION_MARGIN_CHARS = 512


def _read_log_excerpt(paths: Sequence[str | Path], *, max_chars: int = 4000) -> str:
    chunks: list[str] = []
    remaining = max_chars
    for item in paths:
        if remaining <= 0:
            break
        path = Path(item).expanduser()
        try:
            excerpt = redacted_log_tail(path, max_chars=remaining)
        except OSError:
            continue
        chunks.append(f"==> {path} <==\n{excerpt.strip()}")
        remaining -= len(excerpt)
    return "\n\n".join(chunks)


def redacted_log_tail(path: Path, *, max_chars: int) -> str:
    """The last ``max_chars`` characters of a log, with secrets redacted before the cut.

    Job and pipeline logs routinely echo tokens and connection strings. A
    window ``LOG_REDACTION_MARGIN_CHARS`` larger than needed is read; when the
    file is longer than that window, its first (partial) line is dropped -- or,
    for a log without line breaks, the whole margin -- so a secret split by the
    read offset cannot survive without the prefix that identifies it. Only
    then is the text redacted and cut to ``max_chars``: that cut runs on
    already-redacted text, so it cannot expose a secret.
    """

    window = _read_text_tail(path, max_chars=max_chars + LOG_REDACTION_MARGIN_CHARS)
    try:
        truncated = path.stat().st_size > len(window.encode("utf-8"))
    except OSError:
        truncated = True
    if truncated:
        newline = window.find("\n")
        window = window[LOG_REDACTION_MARGIN_CHARS:] if newline < 0 else window[newline + 1 :]
    return redact_capture_text(window)[-max_chars:]


def _read_text_tail(path: Path, *, max_chars: int) -> str:
    """Decode at most the last ``max_chars`` characters of a UTF-8 text file.

    Scheduler logs can be gigabytes, and ``lt hpc finish`` runs inside a
    memory-limited job epilogue, so only the final ``4 * max_chars`` bytes (the
    UTF-8 worst case per character) are read. A multi-byte character split by
    the seek point is dropped rather than decoded as a replacement character.
    """

    max_bytes = _UTF8_MAX_BYTES_PER_CHAR * max_chars
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - max_bytes)
        handle.seek(start)
        data = handle.read(size - start)
    if start > 0:
        skip = 0
        while skip < min(len(data), _UTF8_MAX_BYTES_PER_CHAR - 1) and (data[skip] & 0xC0 == 0x80):
            skip += 1
        data = data[skip:]
    return data.decode("utf-8", errors="replace")[-max_chars:]


def _join_log_excerpt(*parts: str) -> str:
    return "\n".join(part.strip() for part in parts if part and part.strip())


def _state_from_exit_code(exit_code: int | None) -> str:
    if exit_code is None:
        return "finished"
    return "completed" if exit_code == 0 else "failed"


def _default_summary(event_type: str, run_id: str) -> str:
    return f"HPC run {run_id} emitted a {event_type} event."


def _event_type(value: str) -> str:
    cleaned = non_empty(value, "event_type").lower()
    if cleaned not in ALLOWED_EVENT_TYPES:
        allowed = ", ".join(sorted(ALLOWED_EVENT_TYPES))
        raise LTValidationError(f"event_type must be one of {allowed}.")
    return cleaned
