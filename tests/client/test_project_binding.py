"""A failed or late project lookup must leave future captures in the right project."""

import json

import httpx
import pytest

from lab_tracker_client import LabTracker, cli, ids
from tests.support.capture import in_process_tracker


@pytest.fixture
def checkout(tmp_path, monkeypatch, client, admin_auth_headers):
    monkeypatch.chdir(tmp_path)
    binding = tmp_path / "lt_ids.json"
    with in_process_tracker(client, admin_auth_headers) as owner:

        def bind(*args, intercept=None, mode="--yes"):
            def connect():
                transport = httpx.MockTransport(intercept) if intercept else None
                return in_process_tracker(client, admin_auth_headers, transport=transport)

            monkeypatch.setattr(LabTracker, "from_env", connect)
            cli.main(["project", "bind", *args, *([mode] if mode else [])])

        yield binding, bind, owner


@pytest.fixture
def bound_checkout(checkout):
    binding, _, owner = checkout
    previous = owner.get_or_create_project(name="Original").id
    binding.write_text(json.dumps({"project_id": previous, "question_id": "keep"}))
    return checkout


@pytest.mark.parametrize("fault", ["missing-id", "numeric-id", "empty-id", "wrong-name"])
def test_unconfirmed_creation_preserves_the_binding_until_retry(
    bound_checkout, client, fault, capsys
):
    binding, bind, owner = bound_checkout
    before = binding.read_bytes()

    def damage(request):
        response = client.send(request)
        if request.method != "POST":
            return response
        response.raise_for_status()
        reply = response.json()
        data = reply["data"]
        if fault == "wrong-name":
            data.update(project_id="another-project", name="Different")
        elif fault == "missing-id":
            data["note_id"] = data.pop("project_id")
        else:
            data["project_id"] = 123 if fault == "numeric-id" else "   "
        return httpx.Response(201, json=reply)

    select = ("--name", "New", "--create")
    with pytest.raises(SystemExit, match="confirm"):
        bind(*select, intercept=damage)
    assert binding.read_bytes() == before
    assert not capsys.readouterr().out

    bind(*select)
    [saved] = [p for p in owner.iter_projects() if p.name == "New"]
    result = json.loads(capsys.readouterr().out)
    assert not result["created_project"]
    assert result["project_id"] == saved.id == ids()["project_id"]
    assert ids()["question_id"] == "keep"


@pytest.mark.parametrize("step", ["lookup", "creation", "existing"])
def test_late_result_cannot_erase_a_newer_local_choice(bound_checkout, client, step):
    binding, bind, owner = bound_checkout
    preferred = owner.get_or_create_project(name="Preferred").id
    changed = json.dumps({"project_id": preferred, "question_id": "edited"})

    def switch(request):
        response = client.send(request)
        if request.method == ("POST" if step == "creation" else "GET"):
            binding.write_text(changed)
        return response

    target = "Original" if step == "existing" else "New"
    with pytest.raises(SystemExit, match="changed"):
        bind("--name", target, "--create", intercept=switch)
    assert binding.read_text() == changed
    assert ids()["project_id"] == preferred
    assert [p.name for p in owner.iter_projects() if p.name == "New"] == (
        ["New"] if step == "creation" else []
    )
    bind("--name", target, "--create")
    [selected] = [p for p in owner.iter_projects() if p.name == target]
    assert ids()["project_id"] == selected.id
    assert ids()["question_id"] == "edited"


@pytest.mark.parametrize(
    "content", ['{"question_id": ["a","b"]}', '{"project_id":"A","project_id":"B"}']
)
def test_invalid_local_ids_prevent_creating_a_remote_project(bound_checkout, content):
    binding, bind, owner = bound_checkout
    binding.write_text(content)
    with pytest.raises(SystemExit, match="lt_ids.json"):
        bind("--name", "New", "--create")
    assert binding.read_text() == content
    assert [p.name for p in owner.iter_projects()] == ["Original"]


def test_matching_name_cannot_substitute_a_note_id_for_a_project(bound_checkout, client):
    binding, bind, owner = bound_checkout
    selected = owner.get_or_create_project(name="Target").id
    before = binding.read_bytes()

    def damage(request):
        reply = client.send(request).json()
        entry = next(p for p in reply["data"] if p["project_id"] == selected)
        del entry["project_id"]
        entry["note_id"] = "other-record"
        return httpx.Response(200, json=reply)

    with pytest.raises(SystemExit, match="confirm"):
        bind("--name", "Target", intercept=damage)
    assert binding.read_bytes() == before
    bind("--name", "Target")
    assert ids()["project_id"] == selected


def test_offline_binding_warns_without_printing_credentials(bound_checkout, capsys):
    _, bind, _ = bound_checkout

    def unavailable(request):
        raise httpx.ConnectError(
            "Cannot reach https://example.invalid?token=demo-secret", request=request
        )

    bind("--project-id", "offline", intercept=unavailable)
    printed = capsys.readouterr()
    assert "demo-secret" not in printed.out + printed.err
    assert json.loads(printed.out)["warnings"]
    assert ids()["project_id"] == "offline"


def test_concurrent_creation_reports_reuse_of_the_project(bound_checkout, client, capsys):
    _, bind, owner = bound_checkout

    def concurrent_create(request):
        if request.method == "POST":
            owner.get_or_create_project(name="Shared")
        return client.send(request)

    bind("--name", "Shared", "--create", intercept=concurrent_create)
    reported = json.loads(capsys.readouterr().out)
    [shared] = [p for p in owner.iter_projects() if p.name == "Shared"]
    assert reported["project_id"] == ids()["project_id"] == shared.id
    assert reported["created_project"] is False


def test_project_bind_requires_consent(checkout):
    binding, bind, owner = checkout
    owner.get_or_create_project(name="Demo")
    with pytest.raises(SystemExit, match="--yes"):
        bind("--name", "Demo", mode=None)
    assert not binding.exists()


def test_project_bind_dry_run_and_write(checkout, capsys):
    binding, bind, owner = checkout
    project = owner.get_or_create_project(name="Demo")
    bind("--name", "Demo", mode="--dry-run")
    preview = json.loads(capsys.readouterr().out)
    assert preview["action"] == "would-bind"
    assert preview["project_id"] == project.id
    assert "+" in preview["diff"] and project.id in preview["diff"]
    assert not binding.exists()

    bind("--name", "Demo")
    assert json.loads(capsys.readouterr().out)["action"] == "bound"
    assert ids() == {"project_id": project.id, "project_name": "Demo"}


@pytest.mark.parametrize("mode", ["--dry-run", "--yes"])
def test_project_bind_missing_id_has_actionable_cli_error(bound_checkout, mode):
    binding, bind, _ = bound_checkout
    original = binding.read_bytes()
    with pytest.raises(SystemExit) as excinfo:
        bind("--project-id", "missing", mode=mode)

    message = str(excinfo.value)
    assert message.startswith("lt project bind: Project missing")
    assert "current credentials" in message
    assert "lt setup status" in message
    assert "project membership" in message
    assert binding.read_bytes() == original


@pytest.mark.parametrize("selector", ["--project-id", "--name"])
def test_project_bind_finds_project_beyond_list_cap(checkout, capsys, selector):
    binding, bind, _ = checkout
    projects = [{"project_id": f"p-{i}", "name": f"Project {i}"} for i in range(201)]

    def page(request):
        offset = int(request.url.params["offset"])
        limit = min(200, int(request.url.params["limit"]))
        return httpx.Response(
            200,
            json={"data": projects[offset : offset + limit], "meta": {"total": len(projects)}},
        )

    value = "p-200" if selector == "--project-id" else "Project 200"
    bind(selector, value, mode="--dry-run", intercept=page)
    preview = json.loads(capsys.readouterr().out)
    assert preview["project_id"] == "p-200"
    assert preview["project_name"] == "Project 200"
    assert preview["action"] == "would-bind"
    assert not binding.exists()
    bind(selector, value, intercept=page)
    assert ids() == {"project_id": "p-200", "project_name": "Project 200"}


def test_project_bind_preserves_existing_ids_keys(checkout):
    binding, bind, owner = checkout
    project = owner.get_or_create_project(name="Demo")
    binding.write_text(json.dumps({"project_id": "", "question_id": "q-9"}))
    bind("--project-id", project.id)
    assert ids()["project_id"] == project.id
    assert ids()["question_id"] == "q-9"


def test_project_bind_by_id_writes_with_auth_warning_when_lookup_fails(checkout, capsys):
    binding, bind, _ = checkout

    def denied(request):
        return httpx.Response(401, json={"error": {"message": "Sign in"}})

    bind("--project-id", "p-raw", mode="--dry-run", intercept=denied)
    preview = json.loads(capsys.readouterr().out)
    assert preview["action"] == "would-bind"
    assert preview["project_id"] == "p-raw"
    assert "LAB_TRACKER_ACCESS_TOKEN" in preview["warnings"][0]
    assert "setup connect --save-token" in preview["warnings"][0]
    assert not binding.exists()

    bind("--project-id", "p-raw", intercept=denied)
    result = json.loads(capsys.readouterr().out)
    assert result["action"] == "bound"
    assert result["warnings"]
    assert ids() == {"project_id": "p-raw"}


def test_project_bind_fails_loudly_on_ambiguous_name(checkout, client, admin_auth_headers):
    binding, bind, _ = checkout
    for _ in range(2):
        client.post(
            "/projects", headers=admin_auth_headers, json={"name": "Demo"}
        ).raise_for_status()
    with pytest.raises(SystemExit, match="Multiple projects"):
        bind("--name", "Demo")
    assert not binding.exists()


def test_project_bind_create_requires_flag(checkout, capsys):
    binding, bind, owner = checkout
    with pytest.raises(SystemExit, match="--create"):
        bind("--name", "Fresh")
    assert not binding.exists()
    assert owner.list_projects() == []

    bind("--name", "Fresh", "--create")
    payload = json.loads(capsys.readouterr().out)
    assert payload["created_project"] is True
    [project] = owner.list_projects()
    assert project.name == "Fresh"
    assert ids()["project_id"] == project.id


def test_project_bind_create_dry_run_does_not_create(checkout, capsys):
    binding, bind, owner = checkout
    bind("--name", "Fresh", "--create", mode="--dry-run")
    preview = json.loads(capsys.readouterr().out)
    assert preview["action"] == "would-bind"
    assert preview["created_project"] is True
    assert owner.list_projects() == []
    assert not binding.exists()


def test_project_bind_rejects_malformed_ids_file(checkout):
    binding, bind, owner = checkout
    demo = owner.get_or_create_project(name="Demo")
    binding.write_text("{broken")
    with pytest.raises(SystemExit, match="not valid JSON"):
        bind("--project-id", demo.id)
    assert binding.read_text() == "{broken"
