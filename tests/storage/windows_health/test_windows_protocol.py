from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _CLOUD_TAG,
    _MOUNT_TAG,
    _REPARSE_DIRECTORY,
    _SYMLINK_TAG,
    ScriptedDirectoryApi,
    _reparse_buffer,
    _request,
)


def _plain_api() -> ScriptedDirectoryApi:
    return ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "allowed"): 20, (20, "store"): 30},
        final_paths={10: "C:\\", 20: r"C:\allowed", 30: r"C:\allowed\store"},
    )


def test_plain_handle_walk_is_accessible_and_cleanup_is_reverse_owned_order() -> None:
    api = _plain_api()

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\store", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.root_calls == ["C:\\"]
    assert api.component_calls == [(10, "allowed"), (20, "store")]
    assert api.final_path_calls == [10, 20, 30]
    assert api.reparse_calls == []
    assert api.close_calls == [10, 30, 20]


@pytest.mark.parametrize(
    "payload",
    (
        None,
        "",
        "{",
        "[]",
        json.dumps({"v": 1}),
        json.dumps(
            {
                "v": True,
                "op": "inspect-directory",
                "candidate": r"C:\store",
                "roots": ["C:\\"],
            }
        ),
        json.dumps(
            {
                "v": 2,
                "op": "inspect-directory",
                "candidate": r"C:\store",
                "roots": ["C:\\"],
            }
        ),
        json.dumps(
            {
                "v": 1,
                "op": "read-file",
                "candidate": r"C:\store",
                "roots": ["C:\\"],
            }
        ),
        json.dumps(
            {
                "v": 1,
                "op": "inspect-directory",
                "candidate": r"C:\store",
                "roots": [],
            }
        ),
    ),
)
def test_malformed_protocol_fails_without_native_io(payload: str | None) -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})
    assert helper.inspect_directory_request(payload, api=api) == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert api.root_calls == []


def test_bounded_protocol_rejects_too_many_roots_and_oversize_bytes() -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})
    too_many = _request(r"C:\store", tuple("C:\\" for _ in range(65)))
    oversize = " " * (24 * 1024 + 1)

    assert (
        helper.inspect_directory_request(too_many, api=api) == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    )
    assert (
        helper.inspect_directory_request(oversize, api=api) == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    )
    assert api.root_calls == []


def test_protocol_rejects_semantically_equivalent_noncanonical_json() -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})
    canonical = _request(r"C:\données", ("C:\\",))
    noncanonical = json.dumps(
        {
            "v": 1,
            "op": "inspect-directory",
            "candidate": r"C:\données",
            "roots": ["C:\\"],
        },
        ensure_ascii=False,
    )

    assert canonical != noncanonical
    assert (
        helper.inspect_directory_request(noncanonical, api=api)
        == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    )
    assert api.root_calls == []


@pytest.mark.parametrize(
    ("candidate", "roots"),
    (
        (r"C:\sibling\store", (r"C:\allowed",)),
        (r"C:\allowed-other\store", (r"C:\allowed",)),
        (r"C:\ALLOWED\store", (r"C:\allowed",)),
        (r"\\server\share\store", (r"C:\allowed",)),
        (r"\\?\C:\allowed\store", (r"C:\allowed",)),
        (r"C:\allowed\..\outside", (r"C:\allowed",)),
        (r"C:/allowed/store", (r"C:\allowed",)),
        (r"C:\allowed\NUL.txt", (r"C:\allowed",)),
    ),
)
def test_lexical_denials_perform_zero_native_io(
    candidate: str,
    roots: Sequence[str],
) -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})
    assert (
        helper.inspect_directory_request(_request(candidate, roots), api=api)
        == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    )
    assert api.root_calls == []
    assert api.component_calls == []


def test_most_specific_root_prevents_fallback_to_broader_grant() -> None:
    junction = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\allowed\sibling",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "allowed"): 20, (20, "specific"): 30, (30, "link"): 40},
        final_paths={10: "C:\\", 20: r"C:\allowed", 30: r"C:\allowed\specific"},
        attributes={40: _REPARSE_DIRECTORY},
        tags={40: _MOUNT_TAG},
        reparses={40: junction},
    )

    result = helper.inspect_directory_request(
        _request(
            r"C:\allowed\specific\link",
            (r"C:\allowed", r"C:\allowed\specific"),
        ),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert api.component_calls == [
        (10, "allowed"),
        (20, "specific"),
        (30, "link"),
    ]
    assert all(component != "sibling" for _, component in api.component_calls)


def test_operator_root_alias_establishes_resolved_grant_spelling() -> None:
    root_alias = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\D:\actual",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10, "D:\\": 50},
        children={
            (10, "alias"): 20,
            (50, "actual"): 60,
            (60, "store"): 70,
        },
        final_paths={
            10: "C:\\",
            50: "D:\\",
            60: r"D:\actual",
            70: r"D:\actual\store",
        },
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _MOUNT_TAG},
        reparses={20: root_alias},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\alias\store", (r"C:\alias",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.root_calls == ["C:\\", "D:\\"]
    assert api.component_calls == [
        (10, "alias"),
        (50, "actual"),
        (60, "store"),
    ]
    assert 20 not in api.final_path_calls
    assert api.reparse_calls == [20]


@pytest.mark.parametrize(
    "target",
    (r"\??\C:\allowed\root\actual", r"\??\D:\resolved\actual"),
)
def test_candidate_absolute_alias_accepts_either_equivalent_root_spelling(
    target: str,
) -> None:
    root_alias = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\D:\resolved",
    )
    candidate_alias = _reparse_buffer(tag=_MOUNT_TAG, substitute=target)
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10, "D:\\": 50},
        children={
            (10, "allowed"): 11,
            (11, "root"): 12,
            (50, "resolved"): 60,
            (60, "link"): 70,
            (60, "actual"): 80,
        },
        final_paths={
            10: "C:\\",
            11: r"C:\allowed",
            50: "D:\\",
            60: r"D:\resolved",
            80: r"D:\resolved\actual",
        },
        attributes={12: _REPARSE_DIRECTORY, 70: _REPARSE_DIRECTORY},
        tags={12: _MOUNT_TAG, 70: _MOUNT_TAG},
        reparses={12: root_alias, 70: candidate_alias},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\root\link", (r"C:\allowed\root",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.component_calls[-1] == (60, "actual")


def test_escaping_junction_is_denied_before_outside_target_open() -> None:
    escaping = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\outside\remote",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "allowed"): 20, (20, "link"): 30},
        final_paths={10: "C:\\", 20: r"C:\allowed"},
        attributes={30: _REPARSE_DIRECTORY},
        tags={30: _MOUNT_TAG},
        reparses={30: escaping},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\link", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert api.component_calls == [(10, "allowed"), (20, "link")]
    assert 30 not in api.final_path_calls


def test_relative_symlink_rewrites_link_then_dotdot_with_native_semantics() -> None:
    relative = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"..\b",
        relative=True,
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={
            (10, "allowed"): 20,
            (20, "a"): 30,
            (30, "link"): 40,
            (20, "b"): 50,
            (50, "child"): 60,
        },
        final_paths={
            10: "C:\\",
            20: r"C:\allowed",
            30: r"C:\allowed\a",
            50: r"C:\allowed\b",
            60: r"C:\allowed\b\child",
        },
        attributes={40: _REPARSE_DIRECTORY},
        tags={40: _SYMLINK_TAG},
        reparses={40: relative},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\a\link\child", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.component_calls == [
        (10, "allowed"),
        (20, "a"),
        (30, "link"),
        (20, "b"),
        (50, "child"),
    ]


def test_candidate_link_then_dotdot_is_not_pre_normalized() -> None:
    link = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\allowed\a\b",
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={
            (10, "allowed"): 20,
            (20, "link"): 30,
            (20, "a"): 40,
            (40, "b"): 50,
            (40, "store"): 60,
        },
        final_paths={
            10: "C:\\",
            20: r"C:\allowed",
            40: r"C:\allowed\a",
            50: r"C:\allowed\a\b",
            60: r"C:\allowed\a\store",
        },
        attributes={30: _REPARSE_DIRECTORY},
        tags={30: _MOUNT_TAG},
        reparses={30: link},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\link\..\store", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.component_calls == [
        (10, "allowed"),
        (20, "link"),
        (20, "a"),
        (40, "b"),
        (40, "store"),
    ]


def test_leading_candidate_dotdot_is_denied_before_native_io() -> None:
    api = ScriptedDirectoryApi(roots={}, children={}, final_paths={})

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\..\outside", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert api.root_calls == []


def test_relative_symlink_cannot_pop_above_retained_root() -> None:
    escaping = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"..\outside",
        relative=True,
    )
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "allowed"): 20, (20, "link"): 30},
        final_paths={10: "C:\\", 20: r"C:\allowed"},
        attributes={30: _REPARSE_DIRECTORY},
        tags={30: _SYMLINK_TAG},
        reparses={30: escaping},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\link", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    assert all(component != "outside" for _, component in api.component_calls)


@pytest.mark.parametrize(
    "substitute",
    (
        r"\??\Volume{01234567-89ab-cdef-0123-456789abcdef}\\",
        r"\??\UNC\server\share",
        r"\Device\HarddiskVolume1\outside",
        r"\\?\C:\allowed",
    ),
)
def test_mount_and_device_namespaces_fail_closed(substitute: str) -> None:
    raw = _reparse_buffer(tag=_MOUNT_TAG, substitute=substitute)
    with pytest.raises(helper.WindowsLocalStoreHealthDenied):
        helper._parse_reparse_target(raw, _MOUNT_TAG)


def test_cloud_directory_placeholder_remains_eligible_without_payload_read() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "OneDrive"): 20, (20, "store"): 30},
        final_paths={10: "C:\\", 20: r"C:\OneDrive", 30: r"C:\OneDrive\store"},
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _CLOUD_TAG},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\OneDrive\store", (r"C:\OneDrive",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.reparse_calls == []


@pytest.mark.parametrize(
    ("attributes", "tag"),
    (
        (0x80, 0),
        (_REPARSE_DIRECTORY, 0),
        (_REPARSE_DIRECTORY, 0xA000001F),
        (0x400, _CLOUD_TAG),
    ),
)
def test_non_directory_or_unclassifiable_reparse_fails_closed(
    attributes: int,
    tag: int,
) -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "allowed"): 20},
        final_paths={10: "C:\\"},
        attributes={20: attributes},
        tags={20: tag},
    )
    assert (
        helper.inspect_directory_request(
            _request(r"C:\allowed", ("C:\\",)),
            api=api,
        )
        == helper.LOCAL_FILESYSTEM_DENIED_EXIT
    )


def test_raw_parser_checks_exact_header_lengths_offsets_and_utf16() -> None:
    valid = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"..\target",
        relative=True,
    )
    malformed = [
        valid + b"\0\0",
        valid[:4] + (1).to_bytes(2, "little") + valid[6:],
        valid[:8] + (1).to_bytes(2, "little") + valid[10:],
        valid[:10] + (0xFFFF).to_bytes(2, "little") + valid[12:],
        valid[:-1],
        valid[:20] + b"\x00\xd8" + valid[22:],
    ]
    for raw in malformed:
        with pytest.raises(helper.WindowsLocalStoreHealthDenied):
            helper._parse_reparse_target(raw, _SYMLINK_TAG)
    with pytest.raises(helper.WindowsLocalStoreHealthDenied):
        helper._parse_reparse_target(valid, _MOUNT_TAG)


def test_cleanup_failure_changes_success_to_internal_failure_and_attempts_all() -> None:
    api = _plain_api()
    api.close_failures = {30: KeyboardInterrupt("private close detail")}

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\store", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert set(api.close_calls) == {10, 20, 30}


def test_validation_baseexception_is_internal_and_owned_handle_is_closed() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
        attribute_failure=KeyboardInterrupt("private detail"),
    )
    assert (
        helper.inspect_directory_request(
            _request("C:\\", ("C:\\",)),
            api=api,
        )
        == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    )
    assert api.close_calls == [10]


def test_duplicate_live_handle_is_rejected_without_closing_retained_parent() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={(10, "allowed"): 10},
        final_paths={10: "C:\\"},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed", ("C:\\",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_FAILED_EXIT
    assert api.attribute_calls == [10]
    assert api.close_calls == [10]


def test_ownership_bookkeeping_baseexception_closes_new_handle_opaquely() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
    )

    class FailingOwnedHandles(list[int]):
        def append(self, _handle: int, /) -> None:
            raise KeyboardInterrupt("private bookkeeping detail")

    resolver = helper._HandleResolver(
        api,
        owned_handles=FailingOwnedHandles(),
    )

    with pytest.raises(
        helper.WindowsLocalStoreHealthError,
        match=r"^Windows local filesystem verification failed\.$",
    ):
        resolver.inspect(helper._parse_request(_request("C:\\", ("C:\\",))))

    assert api.close_calls == [10]
    assert resolver.close_all()


def test_ownership_bookkeeping_records_failed_best_effort_cleanup() -> None:
    api = ScriptedDirectoryApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
        close_failures={10: KeyboardInterrupt("private close detail")},
    )

    class FailingOwnedHandles(list[int]):
        def append(self, _handle: int, /) -> None:
            raise KeyboardInterrupt("private bookkeeping detail")

    resolver = helper._HandleResolver(
        api,
        owned_handles=FailingOwnedHandles(),
    )

    with pytest.raises(helper.WindowsLocalStoreHealthError):
        resolver.inspect(helper._parse_request(_request("C:\\", ("C:\\",))))

    assert api.close_calls == [10]
    assert not resolver.close_all()


def test_reparse_path_rebind_after_open_uses_retained_exact_handle() -> None:
    original = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\allowed\target",
    )
    rebound = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\outside",
    )

    class RebindingDirectoryApi(ScriptedDirectoryApi):
        def open_component(self, parent: int, component: str) -> int:
            handle = super().open_component(parent, component)
            if (parent, component) == (20, "link"):
                assert handle == 30
                # Simulate an attacker replacing the path entry immediately
                # after the exact no-follow handle has been returned.
                self.children[(parent, component)] = 31
            return handle

    api = RebindingDirectoryApi(
        roots={"C:\\": 10},
        children={
            (10, "allowed"): 20,
            (20, "link"): 30,
            (20, "target"): 40,
            (40, "nested"): 50,
        },
        final_paths={
            10: "C:\\",
            20: r"C:\allowed",
            40: r"C:\allowed\target",
            50: r"C:\allowed\target\nested",
        },
        attributes={30: _REPARSE_DIRECTORY, 31: _REPARSE_DIRECTORY},
        tags={30: _MOUNT_TAG, 31: _MOUNT_TAG},
        reparses={30: original, 31: rebound},
    )

    result = helper.inspect_directory_request(
        _request(r"C:\allowed\link\nested", (r"C:\allowed",)),
        api=api,
    )

    assert result == helper.LOCAL_FILESYSTEM_ACCESSIBLE_EXIT
    assert api.children[(20, "link")] == 31
    assert api.reparse_calls == [30]
    assert 31 not in api.attribute_calls
    assert 31 not in api.close_calls
    assert all(component != "outside" for _, component in api.component_calls)


def test_main_is_output_free_for_accessible_denied_and_malformed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    healthy = _plain_api()
    environment = {
        helper.LOCAL_FILESYSTEM_REQUEST_ENV: _request(
            r"C:\allowed\store",
            (r"C:\allowed",),
        )
    }

    assert helper.main(("helper",), environment, api=healthy) == 0
    assert (
        helper.main(
            ("helper",),
            {helper.LOCAL_FILESYSTEM_REQUEST_ENV: _request(r"C:\other", (r"C:\allowed",))},
            api=healthy,
        )
        == 2
    )
    assert helper.main(("helper",), {}, api=healthy) == 3
    assert helper.main(("helper", "extra"), environment, api=healthy) == 3
    assert capsys.readouterr() == ("", "")
