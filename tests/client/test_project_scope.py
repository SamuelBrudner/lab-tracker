"""Project filters must survive a stale response across paging, reuse and export."""

import httpx
import pytest

from lab_tracker_client import LabTracker, LTAPIError
from lab_tracker_client.export import export_project_provenance
from tests.support.capture import in_process_tracker

CURRENT = "b459bdc8-51cd-4214-810d-465149b8da73"
OTHER = "18b63be3-99b7-47b9-ab80-bf29a3ad293e"


def _page(rows, *, offset=0, total=None):
    meta = {"total": len(rows) if total is None else total, "offset": offset, "limit": 200}
    return httpx.Response(200, json={"data": rows, "meta": meta})


@pytest.mark.parametrize(
    "kind", ["notes", "questions", "sessions", "datasets", "analyses", "claims", "visualizations"]
)
def test_later_page_cannot_add_another_projects_records(kind):
    def respond(request):
        owner = OTHER if int(request.url.params["offset"]) else CURRENT.upper()
        return _page(
            [{"project_id": owner, "title": "Private report"}],
            offset=int(request.url.params["offset"]),
            total=2,
        )

    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(respond)) as sdk:
        read = getattr(sdk, f"list_{kind}")
        with pytest.raises(LTAPIError, match="different project") as exc:
            read(project_id=CURRENT, limit=2)
        assert "Private report" not in str(exc.value)
        assert OTHER not in str(exc.value)
        assert [item.project_id for item in read(limit=2)] == [CURRENT.upper(), OTHER]
        assert read(project_id=CURRENT, limit=1)[0].project_id == CURRENT.upper()


def test_list_respects_the_requested_limit_even_when_the_server_sends_a_larger_page():
    def respond(request):
        return _page([{"note_id": name, "project_id": CURRENT} for name in ("one", "two")])

    with LabTracker(base_url="http://testserver", transport=httpx.MockTransport(respond)) as sdk:
        [first] = sdk.list_notes(project_id=CURRENT, limit=1)
        assert first.note_id == "one"


@pytest.mark.parametrize("kind", ["note", "question"])
def test_reuse_after_switch_does_not_edit_another_projects_matching_record(
    client, admin_auth_headers, kind
):
    # Replay a real, successful list from the old selection. Any write still
    # reaches the app, so a misdirected change is observable after reopening it.
    with in_process_tracker(client, admin_auth_headers) as owner:
        old, new = [owner.get_or_create_project(name=name).id for name in ("Old", "New")]
        if kind == "note":
            saved = owner.upsert_note(project_id=old, content="First pulse")
        else:
            saved = owner.get_or_create_question(project_id=old, text="First pulse?").record
        path = f"/{kind}s"
        stale = client.get(path, params={"project_id": old}, headers=admin_auth_headers)
        stale.raise_for_status()

        def respond(request):
            if request.method == "GET" and request.url.path == path:
                return httpx.Response(200, json=stale.json())
            return client.send(request)

        def save(sdk):
            if kind == "note":
                return sdk.upsert_note(project_id=new, content="First pulse", metadata={"rate": 2})
            return sdk.get_or_create_question(
                project_id=new, text="First pulse?", hypothesis="High rate", on_conflict="update"
            ).record

        with (
            in_process_tracker(
                client, admin_auth_headers, transport=httpx.MockTransport(respond)
            ) as sdk,
            pytest.raises(LTAPIError, match="different project"),
        ):
            save(sdk)
        recovered = save(owner)
        assert recovered.project_id == new
        assert recovered.id != saved.id
        original = client.get(f"{path}/{saved.id}", headers=admin_auth_headers)
        original.raise_for_status()
        record = original.json()["data"]
        if kind == "note":
            assert "rate" not in record["metadata"]
            assert recovered.metadata["rate"] == "2"
        else:
            assert not record.get("hypothesis")
            assert recovered.hypothesis == "High rate"


@pytest.mark.parametrize("kind", ["dataset", "analysis", "claim", "question", "goal"])
def test_export_does_not_write_sidecars_from_a_previous_selection(tmp_path, kind):
    def respond(request):
        path = request.url.path
        if path.endswith(("/provenance", "/ara-artifact")):
            return httpx.Response(200, json={"@id": "other study"})
        if path.endswith("/" + ("analyses" if kind == "analysis" else f"{kind}s")):
            return _page([{f"{kind}_id": "other", "project_id": OTHER}])
        return _page([])

    with (
        LabTracker(base_url="http://testserver", transport=httpx.MockTransport(respond)) as sdk,
        pytest.raises(LTAPIError, match="different project"),
    ):
        export_project_provenance(sdk, project_id=CURRENT, out_dir=str(tmp_path), include_ara=True)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("total", [1, True, -1, "unknown"])
def test_broken_note_lookup_cannot_create_a_second_copy(client, admin_auth_headers, total):
    with in_process_tracker(client, admin_auth_headers) as owner:
        project = owner.get_or_create_project(name="Review").id
        original = owner.upsert_note(project_id=project, content="Pulse")

        def respond(request):
            if request.method == "GET" and request.url.path == "/notes":
                return _page([], total=total)
            return client.send(request)

        with (
            in_process_tracker(
                client, admin_auth_headers, transport=httpx.MockTransport(respond)
            ) as sdk,
            pytest.raises(LTAPIError, match="(?i)retry"),
        ):
            sdk.upsert_note(project_id=project, content="Pulse", metadata={"review": "checked"})
        [saved] = owner.list_notes(project_id=project)
        assert saved.id == original.id
        assert "review" not in saved.metadata
        owner.upsert_note(project_id=project, content="Pulse", metadata={"review": "checked"})
        [recovered] = owner.list_notes(project_id=project)
        assert recovered.id == original.id
        assert recovered.metadata["review"] == "checked"
