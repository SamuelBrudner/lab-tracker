from __future__ import annotations

import io
import json
from collections.abc import Sequence
from typing import cast

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _CLOUD_TAG,
    _DIRECTORY,
    _REPARSE_DIRECTORY,
    _SYMLINK_TAG,
    ScriptedEnumerationApi,
    _entry,
    _enumerate_request,
    _enumeration_payload,
    _reparse_buffer,
)


def _enumeration_api() -> ScriptedEnumerationApi:
    return ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "sub"): 20},
        final_paths={10: "C:\\", 20: r"C:\sub"},
        identities={10: (1, b"r" * 16), 20: (1, b"s" * 16)},
        listings={
            10: [
                _entry("fallback.bin"),
                _entry(
                    "sub",
                    attributes=_DIRECTORY,
                    identity_byte=b"s",
                ),
            ],
            20: [_entry("artifact.dat")],
        },
    )


def _deep_enumeration_api(
    directory_components: Sequence[str],
    leaf: str,
) -> tuple[ScriptedEnumerationApi, int]:
    children: dict[tuple[int, str], int] = {}
    final_paths = {10: "C:\\"}
    identities = {10: (1, (1).to_bytes(16, "little"))}
    listings: dict[int, list[helper._DirectoryEntry]] = {}
    current = 10
    rendered_components: list[str] = []
    for index, component in enumerate(directory_components, start=1):
        child = 10 + index
        children[(current, component)] = child
        child_identity = (index + 1).to_bytes(16, "little")
        listings[current] = [
            _entry(
                component,
                attributes=_DIRECTORY,
                identity=child_identity,
            )
        ]
        rendered_components.append(component)
        final_paths[child] = "C:\\" + "\\".join(rendered_components)
        identities[child] = (1, child_identity)
        current = child
    listings[current] = [_entry(leaf)]
    return (
        ScriptedEnumerationApi(
            roots={"C:\\": 10},
            children=children,
            final_paths=final_paths,
            identities=identities,
            listings=listings,
        ),
        current,
    )


def test_enumeration_zero_limits_are_output_only_and_perform_no_native_io() -> None:
    api = ScriptedEnumerationApi(
        roots={},
        children={},
        final_paths={},
        identities={},
        listings={},
    )
    no_files = io.BytesIO()
    no_directories = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\",),
                max_files=0,
                max_directories=4,
            ),
            api=api,
            output=no_files,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(no_files) == {
        "v": 1,
        "status": "complete",
        "directories": 0,
        "candidates": [],
    }
    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\",),
                max_files=4,
                max_directories=0,
            ),
            api=api,
            output=no_directories,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(no_directories) == {
        "v": 1,
        "status": "limit",
        "directories": 0,
        "candidates": [],
    }
    assert api.root_calls == []


def test_direct_enumeration_rejects_an_empty_root_set() -> None:
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request((), max_files=1, max_directories=0),
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("max_files", True),
        ("max_files", -1),
        ("max_files", 4097),
        ("max_directories", True),
        ("max_directories", -1),
        ("max_directories", 4097),
        ("target_name", ""),
        ("target_name", "nested/name"),
    ),
)
def test_enumeration_protocol_rejects_nonexact_limits_and_target_names(
    field: str,
    value: object,
) -> None:
    payload = cast(
        dict[str, object],
        json.loads(_enumerate_request(("C:\\",))),
    )
    payload[field] = value
    raw = json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    output = io.BytesIO()

    assert helper.execute_request(raw, output=output) == helper.FAILED_EXIT
    assert output.getvalue() == b""


@pytest.mark.parametrize(
    ("target_name", "expected_exit"),
    (
        ("é" * 128, helper.COMPLETE_EXIT),
        ("é" * 255, helper.COMPLETE_EXIT),
        ("😀" * 127 + "a", helper.COMPLETE_EXIT),
        ("é" * 256, helper.FAILED_EXIT),
        ("😀" * 128, helper.FAILED_EXIT),
    ),
)
def test_target_name_uses_windows_utf16_component_budget(
    target_name: str,
    expected_exit: int,
) -> None:
    api = ScriptedEnumerationApi(
        roots={},
        children={},
        final_paths={},
        identities={},
        listings={},
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\",),
                target_name=target_name,
                max_files=0,
            ),
            api=api,
            output=output,
        )
        == expected_exit
    )
    if expected_exit == helper.COMPLETE_EXIT:
        assert _enumeration_payload(output)["status"] == "complete"
    else:
        assert output.getvalue() == b""
    assert api.root_calls == []


@pytest.mark.parametrize("name", ("é" * 128, "é" * 255, "😀" * 127 + "a"))
def test_legal_utf16_component_is_retained_even_when_utf8_exceeds_255(
    name: str,
) -> None:
    api, _parent = _deep_enumeration_api((), name)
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
        "candidates": [{"root_index": 0, "locator": [name]}],
    }


def test_overlong_utf16_file_component_is_limited_before_child_open() -> None:
    name = "é" * 256
    api, _parent = _deep_enumeration_api((), name)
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
    assert api.candidate_component_calls == []
    assert api.candidate_identity_calls == []
    assert api.candidate_children == {}
    assert api.close_calls == [10]


def test_overlong_utf16_directory_component_is_limited_before_child_open() -> None:
    name = "é" * 256
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, name): 20},
        final_paths={10: "C:\\", 20: "C:\\" + name},
        identities={
            10: (1, b"r" * 16),
            20: (1, b"d" * 16),
        },
        listings={
            10: [_entry(name, attributes=_DIRECTORY)],
            20: [_entry("never.bin")],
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
        "status": "limit",
        "directories": 1,
        "candidates": [],
    }
    assert api.component_calls == []
    assert api.identity_calls == [10]
    assert api.close_calls == [10]


def test_exact_windows_utf16_locator_boundary_is_retained() -> None:
    directories = ("d" * 255,) * 63 + ("e" * 254,)
    leaf = "f"
    assert sum(len(component) for component in (*directories, leaf)) + len(directories) == 16 * 1024
    api, _parent = _deep_enumeration_api(directories, leaf)
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_directories=65),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output)["status"] == "complete"
    assert _enumeration_payload(output)["directories"] == 65
    assert _enumeration_payload(output)["candidates"] == [
        {"root_index": 0, "locator": [*directories, leaf]}
    ]


def test_overlong_windows_utf16_file_locator_is_limited_before_child_open() -> None:
    directories = ("d" * 255,) * 63 + ("e" * 254,)
    leaf = "ff"
    assert (
        sum(len(component) for component in (*directories, leaf)) + len(directories)
        == 16 * 1024 + 1
    )
    api, parent = _deep_enumeration_api(directories, leaf)
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_directories=65),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 65,
        "candidates": [],
    }
    assert (parent, leaf) not in api.candidate_component_calls
    assert api.candidate_identity_calls == []
    assert api.candidate_children == {}


def test_overlong_windows_utf16_directory_locator_stops_before_child_open() -> None:
    directories = ("d" * 255,) * 63 + ("e" * 254,)
    api, parent = _deep_enumeration_api(directories, "placeholder.bin")
    child_name = "ff"
    child_handle = 999
    api.listings[parent] = [_entry(child_name, attributes=_DIRECTORY)]
    api.children[(parent, child_name)] = child_handle
    api.final_paths[child_handle] = api.final_paths[parent] + "\\" + child_name
    api.identities[child_handle] = (1, b"x" * 16)
    api.listings[child_handle] = []
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_directories=66),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "limit",
        "directories": 65,
        "candidates": [],
    }
    assert (parent, child_name) not in api.component_calls
    assert child_handle not in api.identity_calls
    assert child_handle not in api.close_calls


def test_one_pass_global_preference_displaces_fallback_at_candidate_cap() -> None:
    api = _enumeration_api()
    api.listings[10].append(_entry("later.bin"))
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\",),
                target_name="artifact.dat",
                max_files=2,
            ),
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
            {"root_index": 0, "locator": ["sub", "artifact.dat"]},
            {"root_index": 0, "locator": ["fallback.bin"]},
        ],
    }
    assert api.enumeration_calls == [10, 20]
    assert all(iterator.closed for iterator in api.iterators)


def test_regular_identity_alias_dedup_promotes_preferred_without_limit() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={
            10: [
                _entry("first-alias.bin", identity_byte=b"x"),
                _entry("artifact.dat", identity_byte=b"x"),
                _entry("other.bin", identity_byte=b"y"),
            ]
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\",),
                target_name="artifact.dat",
                max_files=2,
            ),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [
            {"root_index": 0, "locator": ["artifact.dat"]},
            {"root_index": 0, "locator": ["other.bin"]},
        ],
    }


def test_candidate_identity_mismatch_discards_uncertain_enumeration() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "first.bin"): 101,
            (10, "second.bin"): 102,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        candidate_identities={
            101: (7, b"a" * 16),
            102: (7, b"b" * 16),
        },
        listings={
            10: [
                _entry("first.bin", identity_byte=b"x"),
                _entry("second.bin", identity_byte=b"x"),
            ]
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_files=2),
            api=api,
            output=output,
        )
        == helper.FAILED_EXIT
    )
    assert output.getvalue() == b""
    assert api.candidate_component_calls == [(10, "first.bin")]
    assert api.candidate_identity_calls == [101]
    assert api.close_calls == [101, 10]


def test_file_symlink_identity_mismatch_fails_before_reparse_read() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={(10, "link.bin"): 101},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        candidate_identities={101: (7, b"x" * 16)},
        listings={10: [_entry("link.bin", identity_byte=b"l")]},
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
    assert api.reparse_calls == []
    assert api.close_calls == [101, 10]


def test_exact_handle_classification_skips_unsupported_and_special_files() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={
            (10, "unsupported.bin"): 101,
            (10, "symlink.bin"): 102,
            (10, "special.bin"): 103,
            (10, "ordinary.bin"): 104,
        },
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        candidate_file_types={103: 2},
        listings={
            10: [
                _entry("unsupported.bin"),
                _entry("symlink.bin"),
                _entry("special.bin"),
                _entry("ordinary.bin"),
            ]
        },
        attributes={101: 0x400, 102: 0x400},
        tags={101: 0x8000001B, 102: _SYMLINK_TAG},
        reparses={
            102: _reparse_buffer(
                tag=_SYMLINK_TAG,
                substitute="unsupported.bin",
                relative=True,
            )
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_files=1),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 1,
        "candidates": [{"root_index": 0, "locator": ["ordinary.bin"]}],
    }
    assert api.candidate_component_calls == [
        (10, "unsupported.bin"),
        (10, "symlink.bin"),
        (10, "unsupported.bin"),
        (10, "special.bin"),
        (10, "ordinary.bin"),
    ]
    assert api.candidate_identity_calls == [101, 102, 101, 103, 104]
    assert api.reparse_calls == [102]
    assert api.close_calls == [101, 102, 101, 103, 104, 10]


def test_record_to_directory_race_discards_uncertain_enumeration() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={(10, "raced.bin"): 101},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={10: [_entry("raced.bin")]},
        attributes={101: _DIRECTORY},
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
    assert api.candidate_identity_calls == []
    assert api.close_calls == [101, 10]
    assert all(iterator.closed for iterator in api.iterators)


def test_directory_record_identity_mismatch_fails_before_target_follow() -> None:
    target = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"\??\C:\target",
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "link"): 20, (10, "target"): 30},
        final_paths={10: "C:\\", 30: r"C:\target"},
        identities={
            10: (7, b"r" * 16),
            20: (7, b"x" * 16),
            30: (7, b"t" * 16),
        },
        listings={
            10: [
                _entry(
                    "link",
                    attributes=_REPARSE_DIRECTORY,
                    tag=_SYMLINK_TAG,
                    identity_byte=b"y",
                )
            ],
            30: [_entry("inside.bin")],
        },
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _SYMLINK_TAG},
        reparses={20: target},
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
    assert api.identity_calls == [10, 20]
    assert api.reparse_calls == []
    assert api.enumeration_calls == [10]
    assert api.close_calls == [20, 10]
    assert all(iterator.closed for iterator in api.iterators)


def test_exact_cloud_file_is_eligible_without_payload_or_data_read() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={(10, "cloud.bin"): 101},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={10: [_entry("cloud.bin")]},
        attributes={101: 0x400},
        tags={101: _CLOUD_TAG},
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
    assert _enumeration_payload(output)["candidates"] == [
        {"root_index": 0, "locator": ["cloud.bin"]}
    ]
    assert api.reparse_calls == []
    assert api.candidate_identity_calls == [101]
    assert api.close_calls == [101, 10]


def test_candidate_handle_cleanup_failure_discards_the_entire_response() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        candidate_children={(10, "artifact.bin"): 101},
        final_paths={10: "C:\\"},
        identities={10: (7, b"r" * 16)},
        listings={10: [_entry("artifact.bin")]},
        close_failures={101: KeyboardInterrupt("private candidate close")},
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
    assert api.close_calls == [101, 10]
    assert all(iterator.closed for iterator in api.iterators)


def test_directory_limit_counts_before_query_without_off_by_one() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "one"): 20, (20, "two"): 30},
        final_paths={10: "C:\\", 20: r"C:\one", 30: r"C:\one\two"},
        identities={
            10: (1, b"a" * 16),
            20: (1, b"b" * 16),
            30: (1, b"c" * 16),
        },
        listings={
            10: [
                _entry(
                    "one",
                    attributes=_DIRECTORY,
                    identity_byte=b"b",
                )
            ],
            20: [
                _entry(
                    "two",
                    attributes=_DIRECTORY,
                    identity_byte=b"c",
                )
            ],
            30: [_entry("never.bin")],
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_directories=2),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output)["status"] == "limit"
    assert _enumeration_payload(output)["directories"] == 2
    assert api.enumeration_calls == [10, 20]
    assert 30 not in api.identity_calls
    assert 30 not in api.close_calls


def test_exhausted_directory_cap_opens_no_remaining_child() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={
            (10, "one"): 20,
            (10, "two"): 30,
            (10, "three"): 40,
        },
        final_paths={
            10: "C:\\",
            20: r"C:\one",
            30: r"C:\two",
            40: r"C:\three",
        },
        identities={
            10: (1, b"a" * 16),
            20: (1, b"b" * 16),
            30: (1, b"c" * 16),
            40: (1, b"d" * 16),
        },
        listings={
            10: [
                _entry("one", attributes=_DIRECTORY),
                _entry("two", attributes=_DIRECTORY),
                _entry("three", attributes=_DIRECTORY),
            ],
            20: [],
            30: [],
            40: [],
        },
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
    assert _enumeration_payload(output)["status"] == "limit"
    assert _enumeration_payload(output)["directories"] == 1
    assert api.enumeration_calls == [10]
    assert api.identity_calls == [10]
    assert api.close_calls == [10]


def test_metadata_pressure_returns_a_clean_limit_without_querying_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_name = "directory-" + "x" * 64
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, long_name): 20},
        final_paths={10: "C:\\", 20: rf"C:\{long_name}"},
        identities={10: (1, b"a" * 16), 20: (1, b"b" * 16)},
        listings={10: [_entry(long_name, attributes=_DIRECTORY)], 20: []},
    )
    monkeypatch.setattr(
        helper,
        "MAX_LOCAL_FILESYSTEM_ENUMERATION_METADATA_BYTES",
        160,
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
    assert api.enumeration_calls == [10]
    assert 20 not in api.identity_calls
    assert 20 not in api.close_calls


def test_root_alias_identity_is_enumerated_once_across_all_roots() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10, "D:\\": 20},
        children={},
        final_paths={10: "C:\\", 20: "D:\\"},
        identities={10: (7, b"x" * 16), 20: (7, b"x" * 16)},
        listings={10: [_entry("only.bin")]},
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(
                ("C:\\", "D:\\"),
                max_directories=2,
            ),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output) == {
        "v": 1,
        "status": "complete",
        "directories": 2,
        "candidates": [{"root_index": 0, "locator": ["only.bin"]}],
    }
    assert api.enumeration_calls == [10]
    assert api.close_calls == [10_000, 10, 20]
