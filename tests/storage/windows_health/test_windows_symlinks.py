from __future__ import annotations

import io
from collections.abc import Mapping, Sequence

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _DIRECTORY,
    _REPARSE_DIRECTORY,
    _ROOT_HANDLE,
    _SYMLINK_TAG,
    FakeNtCreateFile,
    ScriptedEnumerationApi,
    _entry,
    _enumerate_request,
    _enumeration_payload,
    _raw_api,
    _registered_enumerate_request,
    _reparse_buffer,
)


def test_file_symlink_promotes_preferred_alias_and_deduplicates_later_target() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "decoy.bin"): 101,
            (10, "artifact.dat"): 102,
            (10, "target.bin"): 103,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry("decoy.bin", identity_byte=b"d"),
                _entry(
                    "artifact.dat",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                ),
                _entry("target.bin", identity_byte=b"t"),
            ]
        },
        attributes={102: 0x400},
        tags={102: _SYMLINK_TAG},
        reparses={
            102: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="target.bin",
                relative=True,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\",),
                target_name="artifact.dat",
                max_files=1,
            ),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["artifact.dat"]}],
    }
    assert api.candidate_component_calls == [
        (10, "decoy.bin"),
        (10, "artifact.dat"),
        (10, "target.bin"),
        (10, "target.bin"),
    ]
    assert api.candidate_identity_calls == [101, 102, 103, 103]
    assert api.reparse_calls == [102]
    assert api.close_calls == [101, 102, 103, 103, 10]


def test_chained_file_symlinks_preserve_first_alias_and_final_identity() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "link-one.bin"): 101,
            (10, "link-two.bin"): 102,
            (10, "target.bin"): 103,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link-one.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"a",
                ),
                _entry(
                    "link-two.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"b",
                ),
                _entry("target.bin", identity_byte=b"t"),
            ]
        },
        attributes={101: 0x400, 102: 0x400},
        tags={101: _SYMLINK_TAG, 102: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="link-two.bin",
                relative=True,
            ),
            102: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="target.bin",
                relative=True,
            ),
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["link-one.bin"]}],
    }
    assert api.reparse_calls == [101, 102, 102]
    assert api.close_calls == [101, 102, 103, 102, 103, 103, 10]


def test_file_symlink_cycle_discards_all_output_and_closes_exact_handles() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "link-one.bin"): 101,
            (10, "link-two.bin"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link-one.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"a",
                )
            ]
        },
        attributes={101: 0x400, 102: 0x400},
        tags={101: _SYMLINK_TAG, 102: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="link-two.bin",
                relative=True,
            ),
            102: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="link-one.bin",
                relative=True,
            ),
        },
    )
    api.candidate_records[(10, "link-two.bin")] = _entry(
        "link-two.bin",
        attributes=0x400,
        tag=_SYMLINK_TAG,
        identity_byte=b"b",
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""
    assert api.candidate_component_calls == [
        (10, "link-one.bin"),
        (10, "link-two.bin"),
        (10, "link-one.bin"),
    ]
    assert api.reparse_calls == [101, 102, 101]
    assert api.close_calls == [101, 102, 101, 10]
    assert all(iterator.closed for iterator in api.iterators)


@pytest.mark.parametrize(
    ("substitute", "relative"),
    (
        (r"..\outside.bin", True),
        (r"\??\D:\outside.bin", False),
    ),
)
def test_file_symlink_escape_fails_before_target_side_open(
    substitute: str,
    relative: bool,
) -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={(10, "link.bin"): 101},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                )
            ]
        },
        attributes={101: 0x400},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute=substitute,
                relative=relative,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.DENIED_EXIT
    )
    assert output.getvalue() == b""
    assert api.candidate_component_calls == [(10, "link.bin")]
    assert api.alias_component_calls == []
    assert api.close_calls == [101, 10]


def test_dangling_file_symlink_is_skipped_and_keeps_retained_candidates() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "decoy.bin"): 101,
            (10, "link.bin"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry("decoy.bin", identity_byte=b"d"),
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                ),
            ]
        },
        attributes={102: 0x400},
        tags={102: _SYMLINK_TAG},
        reparses={
            102: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="missing.bin",
                relative=True,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["decoy.bin"]}],
    }
    assert api.candidate_component_calls == [
        (10, "decoy.bin"),
        (10, "link.bin"),
        (10, "missing.bin"),
    ]
    assert api.close_calls == [101, 102, 10]
    assert all(iterator.closed for iterator in api.iterators)


def test_file_symlink_target_becoming_directory_is_fatal() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "link.bin"): 101,
            (10, "target"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                ),
                _entry(
                    "target",
                    attributes=_DIRECTORY,
                    identity_byte=b"d",
                ),
            ]
        },
        attributes={101: 0x400, 102: _DIRECTORY},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="target",
                relative=True,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""
    assert api.candidate_identity_calls == [101]
    assert api.close_calls == [101, 102, 10]


def test_file_symlink_without_final_leaf_is_fatal() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={(10, "link.bin"): 101},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                )
            ]
        },
        attributes={101: 0x400},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute=".",
                relative=True,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""
    assert api.candidate_component_calls == [(10, "link.bin")]
    assert api.close_calls == [101, 10]


def test_file_symlink_target_cleanup_failure_discards_all_output() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "link.bin"): 101,
            (10, "target.bin"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                ),
                _entry("target.bin", identity_byte=b"t"),
            ]
        },
        attributes={101: 0x400},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="target.bin",
                relative=True,
            )
        },
        close_failures={102: KeyboardInterrupt("private exact-target cleanup")},
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""
    assert api.close_calls == [101, 102, 10]
    assert all(iterator.closed for iterator in api.iterators)


def test_file_symlink_at_directory_cap_is_limited_without_target_follow() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "link.bin"): 101,
            (10, "target.bin"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                )
            ]
        },
        attributes={101: 0x400},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="target.bin",
                relative=True,
            )
        },
    )
    api.candidate_records[(10, "target.bin")] = _entry(
        "target.bin",
        identity_byte=b"t",
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_directories=1),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 1,
        "candidates": [],
    }
    assert api.candidate_component_calls == [(10, "link.bin")]
    assert api.candidate_identity_calls == [101]
    assert api.reparse_calls == []
    assert api.close_calls == [101, 10]


def test_file_symlink_intermediate_directory_is_not_enumerated_or_counted() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "sub"): 20},
        candidate_children={
            (10, "link.bin"): 101,
            (20, "target.bin"): 102,
        },
        final_paths={10: "C:\\", 20: r"C:\sub"},
        identities={
            10: (7, b"r" * 16),
            20: (7, b"s" * 16),
        },
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                )
            ],
            20: [_entry("target.bin", identity_byte=b"t")],
        },
        attributes={101: 0x400},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute=r"sub\target.bin",
                relative=True,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["link.bin"]}],
    }
    assert api.alias_component_calls == [(10, "sub")]
    assert api.component_calls == []
    assert api.enumeration_calls == [10]
    assert api.close_calls == [101, 102, 20, 10]


def test_file_symlink_expansion_ceiling_returns_limit_with_no_candidate() -> None:
    names = [f"link-{index}.bin" for index in range(257)]
    handles = {(10, name): 1_000 + index for index, name in enumerate(names)}
    reparses = {
        1_000 + index: _reparse_buffer(
            tag=_SYMLINK_TAG,
            substitute=(names[index + 1] if index + 1 < len(names) else "never-opened.bin"),
            relative=True,
        )
        for index in range(len(names))
    }
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children=handles,
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    names[0],
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity=(1).to_bytes(16, "little"),
                )
            ]
        },
        attributes={handle: 0x400 for handle in handles.values()},
        tags={handle: _SYMLINK_TAG for handle in handles.values()},
        reparses=reparses,
    )
    for index, name in enumerate(names[1:], start=2):
        api.candidate_records[(10, name)] = _entry(
            name,
            attributes=0x400,
            tag=_SYMLINK_TAG,
            identity=index.to_bytes(16, "little"),
        )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 1,
        "candidates": [],
    }
    assert len(api.candidate_component_calls) == 257
    assert len(api.reparse_calls) == 257
    assert (10, "never-opened.bin") not in api.candidate_component_calls
    assert api.close_calls == [*handles.values(), 10]


def test_file_symlink_target_metadata_pressure_returns_limit_before_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        helper,
        "MAX_LOCAL_FILESYSTEM_ENUMERATION_METADATA_BYTES",
        128,
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "link.bin"): 101,
            (10, "target.bin"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link.bin",
                    attributes=0x400,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                )
            ]
        },
        attributes={101: 0x400},
        tags={101: _SYMLINK_TAG},
        reparses={
            101: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="target.bin",
                relative=True,
            )
        },
    )
    api.candidate_records[(10, "target.bin")] = _entry(
        "target.bin",
        identity_byte=b"t",
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 1,
        "candidates": [],
    }
    assert api.candidate_component_calls == [(10, "link.bin")]
    assert api.reparse_calls == [101]
    assert api.close_calls == [101, 10]


def _keep_and_link_api(
    *,
    link_attributes: int,
    substitute: str,
    children: Mapping[tuple[int, str], int] | None = None,
    listings: Mapping[int, Sequence[helper._DirectoryEntry]] | None = None,
    final_paths: Mapping[int, str] | None = None,
    identities: Mapping[int, tuple[int, bytes]] | None = None,
    access_denied: Sequence[tuple[int, str]] = (),
) -> ScriptedEnumerationApi:
    directory_link = bool(link_attributes & _DIRECTORY)
    link_handle = 20 if directory_link else 102
    return ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={
            **({(10, "link"): 20} if directory_link else {}),
            **dict(children or {}),
        },
        candidate_children=(
            {(10, "keep.bin"): 101}
            if directory_link
            else {(10, "keep.bin"): 101, (10, "link"): 102}
        ),
        final_paths={10: "C:\\", **dict(final_paths or {})},
        identities={10: (7, b"r" * 16), **dict(identities or {})},
        listings={
            10: [
                _entry("keep.bin", identity_byte=b"k"),
                _entry(
                    "link",
                    attributes=link_attributes,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"l",
                ),
            ],
            **dict(listings or {}),
        },
        attributes={link_handle: link_attributes},
        tags={link_handle: _SYMLINK_TAG},
        reparses={
            link_handle: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute=substitute,
                relative=True,
            )
        },
        access_denied=access_denied,
    )


@pytest.mark.parametrize(
    ("link_attributes", "substitute"),
    (
        (0x400, r"gone\artifact.bin"),
        (_REPARSE_DIRECTORY, "gone-dir"),
        (_REPARSE_DIRECTORY, r"gone-parent\inner"),
    ),
)
def test_dangling_symlinks_are_static_skips_that_keep_sibling_candidates(
    link_attributes: int,
    substitute: str,
) -> None:
    api = _keep_and_link_api(
        link_attributes=link_attributes,
        substitute=substitute,
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["keep.bin"]}],
    }
    assert all(iterator.closed for iterator in api.iterators)
    assert sorted(api.close_calls) == sorted(set(api.close_calls))
    assert 10 in api.close_calls


def test_listed_directory_vanishing_before_open_still_fails_closed() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry("keep.bin", identity_byte=b"k"),
                _entry("vanished", attributes=_DIRECTORY, identity_byte=b"v"),
            ]
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""
    assert all(iterator.closed for iterator in api.iterators)


def test_unreadable_listed_directory_is_skipped_as_a_limited_enumeration() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "readable"): 30},
        final_paths={10: "C:\\", 30: r"C:\readable"},
        identities={10: (7, b"r" * 16), 30: (7, b"o" * 16)},
        listings={
            10: [
                _entry("keep.bin", identity_byte=b"k"),
                _entry("private", attributes=_DIRECTORY, identity_byte=b"p"),
                _entry("readable", attributes=_DIRECTORY, identity_byte=b"o"),
            ],
            30: [_entry("sibling.bin", identity_byte=b"s")],
        },
        access_denied=[(10, "private")],
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 2,
        "candidates": [
            {"root_index": 0, "locator": ["keep.bin"]},
            {"root_index": 0, "locator": ["readable", "sibling.bin"]},
        ],
    }
    assert (10, "private") in api.component_calls
    assert api.enumeration_calls == [10, 30]
    assert all(iterator.closed for iterator in api.iterators)


@pytest.mark.parametrize(
    ("link_attributes", "substitute", "denied"),
    (
        (0x400, r"private\artifact.bin", (10, "private")),
        (_REPARSE_DIRECTORY, "private", (10, "private")),
        (_REPARSE_DIRECTORY, r"outer\private", (30, "private")),
    ),
)
def test_symlink_into_unreadable_directory_is_skipped_as_limited(
    link_attributes: int,
    substitute: str,
    denied: tuple[int, str],
) -> None:
    api = _keep_and_link_api(
        link_attributes=link_attributes,
        substitute=substitute,
        children={(10, "outer"): 30},
        final_paths={30: r"C:\outer"},
        identities={30: (7, b"o" * 16)},
        access_denied=[denied],
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["keep.bin"]}],
    }
    assert all(iterator.closed for iterator in api.iterators)
    assert sorted(api.close_calls) == sorted(set(api.close_calls))


@pytest.mark.parametrize("registered", (False, True))
def test_unreadable_enumeration_boundary_remains_denied(registered: bool) -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20, (20, "store"): 30},
        final_paths={10: "C:\\", 20: r"C:\grant", 30: r"C:\grant\store"},
        identities={30: (1, b"s" * 16)},
        listings={30: [_entry("artifact.bin")]},
        access_denied=[(20, "store")] if registered else [(10, "grant")],
    )
    output = io.BytesIO()
    request = (
        _registered_enumerate_request(r"C:\grant\store", r"C:\grant")
        if registered
        else _enumerate_request((r"C:\grant",))
    )

    assert helper.execute_request(request, api=api, output=output) == (helper.DENIED_EXIT)
    assert output.getvalue() == b""


def test_escaping_directory_symlink_denial_is_not_downgraded_to_a_skip() -> None:
    api = _keep_and_link_api(
        link_attributes=_REPARSE_DIRECTORY,
        substitute=r"..\outside",
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.DENIED_EXIT
    )
    assert output.getvalue() == b""


def test_ntcreatefile_access_denied_is_a_distinct_denial() -> None:
    access_denied = FakeNtCreateFile(((0xC0000022, None),))
    api = _raw_api(nt_create_file=access_denied)
    with pytest.raises(helper.WindowsLocalStoreHealthAccessDenied):
        api.open_enumerable_component(_ROOT_HANDLE, "private")

    other = FakeNtCreateFile(((0xC0000043, None),))
    api = _raw_api(nt_create_file=other)
    with pytest.raises(helper.WindowsLocalStoreHealthDenied) as denied:
        api.open_enumerable_component(_ROOT_HANDLE, "busy")
    assert type(denied.value) is helper.WindowsLocalStoreHealthDenied


def test_unopenable_listed_file_is_skipped_as_a_limited_enumeration() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry("keep.bin", identity_byte=b"k"),
                _entry("locked.bin", identity_byte=b"x"),
            ]
        },
        access_denied=[(10, "locked.bin")],
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",)),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["keep.bin"]}],
    }
    assert (10, "locked.bin") in api.candidate_component_calls
