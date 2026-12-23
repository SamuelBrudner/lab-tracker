"""The MATLAB client's offline queue feeds the same `lt outbox sync` as Python.

``tests/fixtures/matlab/offline_figure_event.json`` is a hand-written example
of a legacy event from before the queue used project-specific IDs. It is a figure
saved while the server was down, in a checkout bound to a project, with a
checkout session active and git run facts recorded. The figure bytes are
``b"PNGDATA"`` so its content hash and size hold for any copy of the file.

Where MATLAB or GNU Octave is installed we also run the current client code.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from lab_tracker_client import LabTracker, watch
from lab_tracker_client import cli as lt_cli
from lab_tracker_client.figure import _reset_figure_capture_state_for_tests, savefig
from lab_tracker_client.session_context import encode_session_link_code, set_active_session
from tests.support.capture import download_note, in_process_tracker
from tests.support.multipart import multipart_fields
from tests.support.paths import REPO_ROOT as ROOT

FIXTURE = ROOT / "tests" / "fixtures" / "matlab" / "offline_figure_event.json"
MATLAB_ROOT = ROOT / "matlab"
FIGURE_BYTES = b"PNGDATA"
PROJECT_ID = "4a0c2f55-8f5e-4c3b-9d7a-1f2e3d4c5b6a"
SESSION_ID = "3d4f6a1e-9c2b-4a8e-8f01-2b3c4d5e6f70"
OCTAVE = shutil.which("octave-cli")
MATLAB = shutil.which("matlab")


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _reset_figure_capture_state_for_tests()
    for key in [key for key in os.environ if key.startswith("LAB_TRACKER_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LAB_TRACKER_CONFIG_DIR", str(tmp_path / "lt-config"))
    yield
    _reset_figure_capture_state_for_tests()


def _checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "analysis"
    (repo / "figs").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)  # noqa: S603, S607
    (repo / "lt_ids.json").write_text(json.dumps({"project_id": PROJECT_ID}), encoding="utf-8")
    (repo / "figs" / "trace.png").write_bytes(FIGURE_BYTES)
    return repo


def _matlab_event_in(repo: Path) -> Path:
    """Place the fixture in ``repo``'s outbox as MATLAB would have written it there."""

    event = json.loads(FIXTURE.read_text(encoding="utf-8"))
    figure = (repo / "figs" / "trace.png").resolve()
    root = repo.resolve()
    event["source"].update(
        {"path": str(figure), "uri": figure.as_uri(), "root": str(root), "root_uri": root.as_uri()}
    )
    outbox = root / ".lab-tracker" / "outbox" / "watch"
    outbox.mkdir(parents=True)
    # queueOffline.m names the file as watch.event_path does; the Octave test
    # checks that on MATLAB's own output.
    path = outbox / "figure-figs-trace.png.staged-note.figure-2d4566582844690f.json"
    path.write_text(json.dumps(event, separators=(",", ":")) + "\n", encoding="utf-8")
    return path


def test_matlab_and_python_queue_the_same_figure_for_the_same_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _checkout(tmp_path)
    monkeypatch.chdir(repo)

    def server(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/sessions/{SESSION_ID}":
            return httpx.Response(200, json={"data": {"project_id": PROJECT_ID}})
        raise httpx.ConnectError("offline", request=request)

    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(server)) as client:
        set_active_session(SESSION_ID, client=client)
        queued = savefig(None, repo / "figs" / "trace.png", client=client, project_id=PROJECT_ID)

    assert queued.action == "queued"
    python = watch.read_event(Path(queued.queued_event))
    matlab = watch.read_event(FIXTURE)
    assert (
        matlab["context"]
        == python["context"]
        == {
            "project_id": PROJECT_ID,
            "question_id": None,
            "dataset_ids": [],
            "tags": [],
            "session_id": SESSION_ID,
        }
    )
    for field in ("capture_id", "event_id", "capture_kind", "sink"):
        assert matlab[field] == python[field]
    for field in ("content_hash", "size_bytes", "relative_path", "session_project_id"):
        assert matlab["source"][field] == python["source"][field]
    for field in ("title", "status", "client_capture_id"):
        assert matlab["payload"][field] == python["payload"][field]
    assert matlab["event_id"] == f"figure-{matlab['source']['content_hash'][:16]}"
    assert matlab["payload"]["client_capture_id"] == matlab["capture_id"]
    assert not any(key.startswith("evidence_") for key in matlab["payload"]["metadata"])
    assert "declared_target_source" not in matlab["payload"]["metadata"]
    assert matlab["payload"]["metadata"]["capture_session_link_code"] == encode_session_link_code(
        SESSION_ID
    )


@pytest.mark.parametrize("same_project", [True, False])
def test_lt_outbox_sync_delivers_a_matlab_queued_figure_like_a_python_one(
    same_project: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _checkout(tmp_path)
    event_path = _matlab_event_in(repo)
    assert watch.event_path(watch.read_event(event_path), event_path.parent) == event_path

    if not same_project:
        event = json.loads(event_path.read_text())
        event["source"]["session_project_id"] = "another-project"
        event_path.write_text(json.dumps(event))
    uploads: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/notes":
            return httpx.Response(
                200, json={"data": [], "meta": {"limit": 200, "offset": 0, "total": 0}}
            )
        if request.method == "POST" and request.url.path == "/notes/upload-file":
            uploads.append(request)
            return httpx.Response(201, json={"data": {"note_id": "note-matlab"}})
        return httpx.Response(500, json={"error": {"message": "unexpected"}})

    class _FromEnv:
        @staticmethod
        def from_env(**_kwargs: object) -> LabTracker:
            return LabTracker(base_url="http://testserver", transport=httpx.MockTransport(server))

    monkeypatch.setattr(lt_cli, "LabTracker", _FromEnv)
    lt_cli.main(["outbox", "sync", "--repo", str(repo)])
    capsys.readouterr()

    assert len(uploads) == 1
    fields = multipart_fields(uploads[0])
    assert FIGURE_BYTES in uploads[0].content
    assert fields["project_id"] == PROJECT_ID
    assert fields["status"] == "staged"
    assert fields["client_capture_id"] == "figure:figs/trace.png"
    metadata = json.loads(fields["metadata"])
    if same_project:
        assert json.loads(fields["targets"]) == [
            {"entity_type": "session", "entity_id": SESSION_ID}
        ]
        assert metadata["declared_target_source"] == "config_default"
    else:
        assert not json.loads(fields.get("targets", "[]"))
        assert "declared_target_source" not in metadata
    assert metadata["watch_session_id"] == SESSION_ID
    assert metadata["evidence_adapter"] == "lab-tracker-matlab-figure"
    assert metadata["evidence_source_provider"] == "local-figure"
    assert metadata["evidence_source_external_id"] == "figure:figs/trace.png"
    assert metadata["evidence_content_hash"] == (
        "2d4566582844690f8634a8b2534ea5221560038c6c0650c99140759bad603ae2"
    )
    assert metadata["watch_session_source"] == "active"
    assert metadata["capture_session_id"] == SESSION_ID
    assert metadata["run_git_commit"] == "cb62d8dc3b2525f64a11880413c1a25e54c386c5"
    assert metadata["run_git_dirty"] is True
    assert metadata["run_repo_remote_url"] == "github.com/lab/analysis"
    assert metadata["capture_host_label"] == "bench-pc"
    assert metadata["figure_full_size_bytes"] == len(FIGURE_BYTES)
    sync = watch.read_event(event_path)["sync"]
    assert (sync["status"], sync["note_id"]) == ("synced", "note-matlab")


@pytest.mark.parametrize("change", ["changed", "missing"])
def test_matlab_sync_skips_stale_files_until_another_save(tmp_path, change):
    repo = _checkout(tmp_path)
    outbox = _matlab_event_in(repo).parent
    figure = repo / "figs" / "trace.png"
    if change == "missing":
        figure.unlink()
    else:
        figure.write_bytes(b"PNGDATB")  # Same length as the original.

    def unexpected(request):
        pytest.fail(f"Stale file reached the server at {request.url.path}")

    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(unexpected)) as lt:
        [first] = watch.sync_outbox_path(lt, outbox)["results"]
        assert first["action"] == "stale"
        assert change in first["error"]
        figure.write_bytes(FIGURE_BYTES)
        [second] = watch.sync_outbox_path(lt, outbox)["results"]
        assert (second["action"], second["reason"]) == ("skipped", "stale")


OCTAVE_SCRIPT = """
addpath(getenv('LT_MATLAB_ROOT'));
fake = struct('ProjectId', '', 'BaseUrl', 'http://127.0.0.1:9', ...
    'uploadFigure', @(varargin) error('MATLAB:webservices:ConnectionRefused', ...
        'Could not connect to http://127.0.0.1:9: connection refused'));
warning('off', 'all');
first = labtracker.uploadFigure(getenv('LT_FIGURE'), 'Client', fake, ...
    'Metadata', struct('analysis_name', 'octave'));
% The server is reachable again. A premature retry would now succeed.
fake.uploadFigure = @(varargin) struct('action', 'uploaded');
second = labtracker.uploadFigure(getenv('LT_FIGURE'), 'Client', fake);
healthy = fake;
healthy.BaseUrl = 'https://healthy.invalid';
other = labtracker.uploadFigure(getenv('LT_FIGURE'), 'Client', healthy);
assert(strcmp(other.action, 'uploaded'));
printf('%s\\n%s\\n%s\\n%s\\n', first.action, first.queued_event, second.action, second.reason);
"""


@pytest.mark.slow
@pytest.mark.matlab
@pytest.mark.octave
@pytest.mark.skipif(OCTAVE is None, reason="GNU Octave (octave-cli) is not installed")
def test_octave_runs_the_matlab_offline_queue_end_to_end(tmp_path: Path) -> None:
    """The real +labtracker code, under Octave with a client whose upload
    fails the way MATLAB's HTTP layer does when the server is down: the save
    is queued into the checkout's outbox, a second save is queued without
    another connection attempt, and Python reads and names the event the
    same way."""

    repo = _checkout(tmp_path)
    subprocess.run(  # noqa: S603, S607 - fixed git command in a temp repo.
        ["git", "-C", str(repo), "remote", "add", "origin", "https://tok@github.com/Lab/Analysis"],
        check=True,
    )
    script = tmp_path / "queue.m"
    script.write_text(OCTAVE_SCRIPT, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("LAB_TRACKER_")}
    env.update(
        {
            "LT_MATLAB_ROOT": str(MATLAB_ROOT),
            "LT_FIGURE": str(repo / "figs" / "trace.png"),
            "LAB_TRACKER_SESSION_ID": encode_session_link_code(SESSION_ID),
        }
    )
    assert OCTAVE is not None
    completed = subprocess.run(  # noqa: S603 - fixed octave-cli, test-authored script.
        [OCTAVE, "--no-gui", "--quiet", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=repo,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    action, queued, second_action, second_reason = completed.stdout.strip().splitlines()[-4:]
    assert (action, second_action, second_reason) == ("queued", "queued", "offline_queued")

    event_path = Path(queued)
    outbox = repo.resolve() / ".lab-tracker" / "outbox" / "watch"
    assert event_path.parent == outbox
    assert [path.name for path in outbox.iterdir()] == [event_path.name]
    event = watch.read_event(event_path)
    assert watch.event_path(event, outbox) == event_path

    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw = json.loads(event_path.read_text(encoding="utf-8"))
    assert set(raw) == set(fixture)
    assert set(raw["source"]) == set(fixture["source"]) - {"session_project_id"}
    assert event["context"]["project_id"] == PROJECT_ID
    assert event["context"]["session_id"] == SESSION_ID
    assert event["source"]["session_context"] == "env"
    assert event["source"]["content_hash"] == fixture["source"]["content_hash"]
    metadata = event["payload"]["metadata"]
    assert metadata["analysis_name"] == "octave"
    assert metadata["run_repo_remote_url"] == "github.com/lab/analysis"
    assert metadata["run_git_dirty"] is True
    assert "run_git_commit" not in metadata  # a repository without a commit yet
    assert metadata["capture_session_link_code"] == encode_session_link_code(SESSION_ID)
    assert set(fixture["payload"]["metadata"]) - {"analysis_name"} <= set(metadata) | {
        "run_git_commit"
    }


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _save_offline(repo: Path, script: str, **variables: str) -> None:
    (repo / "offline_response.m").write_text(
        "function result = offline_response(varargin)\n"
        "    error('MATLAB:webservices:ConnectionRefused', 'offline');\n"
        "end\n"
    )
    (repo / "save_offline.m").write_text(
        """addpath(getenv('LT_MATLAB_ROOT'));
if ~exist('OCTAVE_VERSION', 'builtin')
    setenv('PATH', pwd);
end
fake = struct('ProjectId', '', 'BaseUrl', 'https://offline.invalid', ...
    'uploadFigure', @offline_response);
"""
        + script
        + """
if ~exist('OCTAVE_VERSION', 'builtin')
    environment = pyenv;
    assert(~strcmp(char(environment.Status), 'Loaded'));
end
"""
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("LAB_TRACKER_")}
    env.update(
        LT_MATLAB_ROOT=str(MATLAB_ROOT),
        LAB_TRACKER_CONFIG_DIR=str(repo.parent / "config"),
        **variables,
    )
    if MATLAB:
        command = [MATLAB, "-batch", "run('save_offline.m')"]
    else:
        assert OCTAVE is not None
        # Octave calls tools such as mv for file operations. Keep those
        # available while making the Python launchers fail visibly.
        for name in ("python", "python3"):
            blocked = repo / name
            blocked.write_text('#!/bin/sh\ntouch "$LT_PYTHON_CALLED"\nexit 127\n')
            blocked.chmod(0o755)
        env["LT_PYTHON_CALLED"] = str(repo / "python-called")
        env["PATH"] = str(repo) + os.pathsep + env["PATH"]
        command = [OCTAVE, "--no-gui", "--quiet", "save_offline.m"]
    completed = subprocess.run(
        command, cwd=repo, env=env, text=True, capture_output=True, timeout=180
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not (repo / "python-called").exists()


@pytest.mark.slow
@pytest.mark.matlab
@pytest.mark.skipif(not (MATLAB or OCTAVE), reason="requires MATLAB or GNU Octave")
def test_outside_figures_with_the_same_name_keep_both_images(tmp_path, client, admin_auth_headers):
    repo = _checkout(tmp_path)
    images = {}
    for folder in ("first", "second"):
        path = tmp_path / folder / "trace.png"
        path.parent.mkdir()
        path.write_bytes(PNG + folder.encode())
        images[path.resolve().as_uri()] = path.read_bytes()
    with in_process_tracker(client, admin_auth_headers) as tracker:
        project = tracker.get_or_create_project(name="Outside figures").id
        _save_offline(
            repo,
            """
for folder = {'first', 'second', 'first'}
    saved = labtracker.uploadFigure(fullfile('..', folder{1}, 'trace.png'), ...
        'Client', fake, 'ProjectId', getenv('LT_PROJECT'), 'RunMetadata', false);
    assert(strcmp(saved.action, 'queued'));
end
""",
            LT_PROJECT=project,
        )
        for _ in range(2):
            assert not watch.sync_outbox_path(tracker, repo / ".lab-tracker/outbox/watch")["errors"]
        notes = tracker.list_notes(project_id=project)
    assert len(notes) == len({note.id for note in notes}) == 2
    assert {
        note["metadata"]["evidence_source_uri"]: download_note(client, admin_auth_headers, note)
        for note in notes
    } == images


@pytest.mark.slow
@pytest.mark.matlab
@pytest.mark.skipif(not (MATLAB or OCTAVE), reason="requires MATLAB or GNU Octave")
def test_resaving_a_restored_matlab_figure_delivers_it_once(tmp_path, client, admin_auth_headers):
    repo = _checkout(tmp_path)
    figure = repo / "figs" / "trace.png"
    outbox = repo / ".lab-tracker" / "outbox" / "watch"
    script = """
saved = labtracker.uploadFigure('figs/trace.png', 'Client', fake, ...
    'ProjectId', getenv('LT_PROJECT'), 'RunMetadata', false);
assert(strcmp(saved.action, 'queued'));
"""
    with in_process_tracker(client, admin_auth_headers) as tracker:
        project = tracker.get_or_create_project(name="Restored").id
        figure.write_bytes(PNG)
        _save_offline(repo, script, LT_PROJECT=project)
        figure.unlink()
        [first] = watch.sync_outbox_path(tracker, outbox)["results"]
        assert first["action"] == "stale"
        assert not tracker.list_notes(project_id=project)

        figure.write_bytes(PNG)
        _save_offline(repo, script, LT_PROJECT=project)
        for _ in range(2):
            assert not watch.sync_outbox_path(tracker, outbox)["errors"]
        [note] = tracker.list_notes(project_id=project)
        assert download_note(client, admin_auth_headers, note) == PNG


@pytest.mark.slow
@pytest.mark.matlab
@pytest.mark.skipif(not (MATLAB or OCTAVE), reason="requires MATLAB or GNU Octave")
def test_offline_figures_respect_preview_limits_and_reach_each_project_once(
    tmp_path: Path, client, admin_auth_headers
) -> None:
    repo = _checkout(tmp_path)
    (repo / "figs" / "trace.png").write_bytes(PNG)
    # Keep the limit tests independent of the local graphics backend.
    figures = {}
    for name, size in (("custom.svg", 8_192), ("default.svg", 2_000_001)):
        path = repo / "figs" / name
        data = b'<svg xmlns="http://www.w3.org/2000/svg"><desc>' + b"x" * size + b"</desc></svg>"
        path.write_bytes(data)
        figures[path.resolve().as_uri()] = (path, data)
    with in_process_tracker(client, admin_auth_headers) as tracker:
        first, second = [tracker.get_or_create_project(name=name).id for name in ("A", "B")]
        _save_offline(
            repo,
            """
saved = labtracker.uploadFigure('figs/custom.svg', 'Client', fake, ...
    'ProjectId', getenv('LT_FIRST'), 'PreviewMaxBytes', 4096, 'RunMetadata', false);
assert(strcmp(saved.action, 'queued'));
% Only the endpoint that failed should queue saves during its cooldown.
fake.uploadFigure = @(varargin) struct('action', 'uploaded');
healthy = fake;
healthy.BaseUrl = 'https://healthy.invalid';
other = labtracker.uploadFigure('figs/trace.png', 'Client', healthy, ...
    'ProjectId', getenv('LT_FIRST'), 'RunMetadata', false);
assert(strcmp(other.action, 'uploaded'));
saved = labtracker.uploadFigure('figs/default.svg', 'Client', fake, ...
    'ProjectId', getenv('LT_FIRST'), 'RunMetadata', false);
assert(strcmp(saved.action, 'queued'));
saved = labtracker.uploadFigure('figs/custom.svg', 'Client', fake, ...
    'ProjectId', getenv('LT_SECOND'), 'PreviewMaxBytes', 4096, 'RunMetadata', false);
assert(strcmp(saved.action, 'queued'));
metadata = struct("analysis_name", "sine-smoke", "sample_id", 'sample-name', ...
    "accepted", false, "replicate", 0);
for project = {getenv('LT_FIRST'), getenv('LT_FIRST'), getenv('LT_SECOND')}
    saved = labtracker.uploadFigure('figs/trace.png', 'Client', fake, ...
        'ProjectId', project{1}, 'RunMetadata', false, 'Metadata', metadata);
    assert(strcmp(saved.action, 'queued'));
end
""",
            LT_FIRST=first,
            LT_SECOND=second,
        )
        for _ in range(2):
            assert not watch.sync_outbox_path(tracker, repo / ".lab-tracker/outbox/watch")["errors"]
        notes = tracker.list_notes()
    trace = (repo / "figs" / "trace.png").resolve().as_uri()
    custom = (repo / "figs" / "custom.svg").resolve().as_uri()
    expected = {(first, uri) for uri in figures} | {
        (first, trace),
        (second, trace),
        (second, custom),
    }
    assert len(notes) == len(expected)
    assert {(n["project_id"], n["metadata"]["evidence_source_uri"]) for n in notes} == expected
    for note in notes:
        assert note["status"] == "staged"
        uri = note["metadata"]["evidence_source_uri"]
        body = download_note(client, admin_auth_headers, note)
        if uri == trace:
            assert body == PNG
            metadata = note["metadata"]
            assert metadata["analysis_name"] == "sine-smoke"
            assert metadata["sample_id"] == "sample-name"
            assert str(metadata["accepted"]).lower() == "false"
            assert int(metadata["replicate"]) == 0
        else:
            path, original = figures[uri]
            _assert_pointer(body, uri, original)
            assert path.read_bytes() == original


def _assert_pointer(body: bytes, uri: str, original: bytes) -> None:
    assert len(body) <= 4096
    assert uri.encode() in body
    assert hashlib.sha256(original).hexdigest().encode() in body
    assert str(len(original)).encode() in body


def test_legacy_matlab_save_uses_default_limit_on_sync(tmp_path, client, admin_auth_headers):
    repo = _checkout(tmp_path)
    path = _matlab_event_in(repo)
    event = json.loads(path.read_text())
    image = FIGURE_BYTES + bytes(2_000_000)
    Path(event["source"]["path"]).write_bytes(image)
    digest = hashlib.sha256(image).hexdigest()
    event["source"].update(content_hash=digest, size_bytes=len(image))
    event["payload"]["metadata"].update(
        figure_full_size_bytes=len(image),
        figure_content_hash_current=digest,
        content_hash_current=digest,
    )
    with in_process_tracker(client, admin_auth_headers) as tracker:
        project = tracker.get_or_create_project(name="Legacy sync").id
        event["context"]["project_id"] = project
        path.write_text(json.dumps(event))
        for _ in range(2):
            assert not watch.sync_outbox_path(tracker, path.parent)["errors"]
        (note,) = tracker.list_notes(project_id=project)
    _assert_pointer(download_note(client, admin_auth_headers, note), event["source"]["uri"], image)


CONTEXT_SCRIPT = """
addpath(getenv('LT_MATLAB_ROOT'));
[project, source] = labtracker.internal.captureProject(getenv('LT_FIGURE'), '');
session = labtracker.internal.activeSession();
if isempty(session)
    printf('%s\\n%s\\n-\\n-\\n', project, source);
else
    printf('%s\\n%s\\n%s\\n%s\\n', project, source, session.session_id, session.source);
end
"""


def _octave_context(repo: Path, env_extra: dict[str, str]) -> list[str]:
    script = repo.parent / "context.m"
    script.write_text(CONTEXT_SCRIPT, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("LAB_TRACKER_")}
    env.update({"LT_MATLAB_ROOT": str(MATLAB_ROOT), "LT_FIGURE": str(repo / "figs" / "trace.png")})
    env.update(env_extra)
    assert OCTAVE is not None
    completed = subprocess.run(  # noqa: S603 - fixed octave-cli, test-authored script.
        [OCTAVE, "--no-gui", "--quiet", str(script)],
        capture_output=True,
        text=True,
        env=env,
        cwd=repo,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed.stdout.strip().splitlines()[-4:]


@pytest.mark.slow
@pytest.mark.matlab
@pytest.mark.octave
@pytest.mark.skipif(OCTAVE is None, reason="GNU Octave (octave-cli) is not installed")
def test_octave_resolves_project_and_session_like_the_python_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lab_tracker_client.capture_project import resolve_capture_project
    from lab_tracker_client.session_context import read_active_session

    repo = _checkout(tmp_path)
    session_file = repo / ".lab-tracker" / "session.json"
    session_file.parent.mkdir()

    def both(env_extra: dict[str, str]) -> tuple[list[str], list[str]]:
        for key, value in env_extra.items():
            monkeypatch.setenv(key, value)
        monkeypatch.chdir(repo)
        project = resolve_capture_project(repo / "figs" / "trace.png", project_id=None)
        active = read_active_session()
        python = [
            project.project_id if project else "",
            project.source.value if project else "",
            active["session_id"] if active else "-",
            active["source"] if active else "-",
        ]
        for key in env_extra:
            monkeypatch.delenv(key)
        return _octave_context(repo, env_extra), python

    # A live checkout session recorded by `lt session use`, named by link code.
    session_file.write_text(
        json.dumps(
            {
                "version": 1,
                "session_id": encode_session_link_code(SESSION_ID),
                "project_id": PROJECT_ID,
                "expires_at": "2999-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    octave, python = both({})
    assert octave == python == [PROJECT_ID, "checkout", SESSION_ID, "checkout"]

    # The environment wins for both the project and the session.
    other_session = "0f0e0d0c-0b0a-4908-8706-050403020100"
    octave, python = both(
        {"LAB_TRACKER_PROJECT_ID": "project-env", "LAB_TRACKER_SESSION_ID": other_session}
    )
    assert octave == python == ["project-env", "environment", other_session, "env"]

    # An expired session is no session; a checkout named only by its watch
    # config still resolves to that project, as an unbound source.
    session_file.write_text(
        json.dumps({"session_id": SESSION_ID, "expires_at": "2001-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    (repo / "lt_ids.json").unlink()
    (repo / ".lab-tracker" / "watch.json").write_text(
        json.dumps({"version": 1, "project_id": "project-watch", "watches": []}),
        encoding="utf-8",
    )
    octave, python = both({})
    assert octave == python == ["project-watch", "watch_config", "-", "-"]
