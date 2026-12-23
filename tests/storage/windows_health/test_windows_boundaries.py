from __future__ import annotations

import io

import pytest

import lab_tracker._windows_local_store_health_helper as helper
from tests.storage.windows_health.helpers import (
    _CLOUD_TAG,
    _MOUNT_TAG,
    _REPARSE_DIRECTORY,
    _SYMLINK_TAG,
    ScriptedEnumerationApi,
    _entry,
    _enumerate_request,
    _enumeration_payload,
    _registered_enumerate_request,
    _reparse_buffer,
)


def test_safe_relative_junction_is_resolved_beneath_retained_boundary() -> None:
    target = _reparse_buffer(
        tag=_MOUNT_TAG,
        substitute=r"\??\C:\target",
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "link"): 20, (10, "target"): 30},
        final_paths={10: "C:\\", 30: r"C:\target"},
        identities={10: (1, b"r" * 16), 30: (1, b"t" * 16)},
        listings={
            10: [_entry("link", attributes=_REPARSE_DIRECTORY, tag=_MOUNT_TAG)],
            30: [_entry("inside.bin")],
        },
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _MOUNT_TAG},
        reparses={20: target},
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
        {"root_index": 0, "locator": ["link", "inside.bin"]}
    ]
    assert api.reparse_calls == [20]
    assert api.enumeration_calls == [10, 30]


def test_escaping_relative_junction_fails_before_target_open_and_output() -> None:
    escaping = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"..\outside",
        relative=True,
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "link"): 20},
        final_paths={10: "C:\\"},
        identities={10: (1, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "link",
                    attributes=_REPARSE_DIRECTORY,
                    tag=_SYMLINK_TAG,
                )
            ]
        },
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _SYMLINK_TAG},
        reparses={20: escaping},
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
    assert all(component != "outside" for _, component in api.component_calls)
    assert all(iterator.closed for iterator in api.iterators)


@pytest.mark.parametrize(
    "substitute",
    (
        r"\??\Volume{01234567-89ab-cdef-0123-456789abcdef}\\",
        r"\??\UNC\server\share",
        r"\Device\HarddiskVolume1\outside",
    ),
)
def test_unsupported_junction_namespaces_emit_no_partial_response(
    substitute: str,
) -> None:
    raw = _reparse_buffer(tag=_MOUNT_TAG, substitute=substitute)
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "link"): 20},
        final_paths={10: "C:\\"},
        identities={10: (1, b"r" * 16)},
        listings={10: [_entry("link", attributes=_REPARSE_DIRECTORY, tag=_MOUNT_TAG)]},
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _MOUNT_TAG},
        reparses={20: raw},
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


def test_cloud_directory_uses_the_same_handle_without_payload_or_reopen() -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "cloud"): 20},
        final_paths={10: "C:\\", 20: r"C:\cloud"},
        identities={10: (1, b"r" * 16), 20: (1, b"c" * 16)},
        listings={
            10: [
                _entry(
                    "cloud",
                    attributes=_REPARSE_DIRECTORY,
                    tag=_CLOUD_TAG,
                    identity_byte=b"c",
                )
            ],
            20: [_entry("hydrated.bin")],
        },
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _CLOUD_TAG},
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
    assert api.component_calls == [(10, "cloud")]
    assert api.reparse_calls == []
    assert api.enumeration_calls == [10, 20]


def test_registered_store_is_the_non_popable_enumeration_boundary() -> None:
    escaping = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=r"..\sibling",
        relative=True,
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={
            (10, "grant"): 20,
            (20, "store"): 30,
            (30, "escape"): 40,
            (20, "sibling"): 50,
        },
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            30: r"C:\grant\store",
            50: r"C:\grant\sibling",
        },
        identities={30: (1, b"s" * 16)},
        listings={
            30: [
                _entry(
                    "escape",
                    attributes=_REPARSE_DIRECTORY,
                    tag=_SYMLINK_TAG,
                )
            ]
        },
        attributes={40: _REPARSE_DIRECTORY},
        tags={40: _SYMLINK_TAG},
        reparses={40: escaping},
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _registered_enumerate_request(
                r"C:\grant\store",
                r"C:\grant",
            ),
            api=api,
            output=output,
        )
        == helper.DENIED_EXIT
    )
    assert output.getvalue() == b""
    assert (20, "sibling") not in api.component_calls


def test_registered_store_rebind_enumerates_the_retained_original_handle() -> None:
    class RebindingStoreApi(ScriptedEnumerationApi):
        def open_enumerable_component(
            self,
            parent: int,
            component: str,
        ) -> int:
            handle = super().open_enumerable_component(parent, component)
            if (parent, component) == (20, "store"):
                assert handle == 30
                self.children[(parent, component)] = 31
            return handle

    api = RebindingStoreApi(
        roots={"C:\\": 10},
        children={(10, "grant"): 20, (20, "store"): 30},
        final_paths={
            10: "C:\\",
            20: r"C:\grant",
            30: r"C:\grant\retained-store",
            31: r"C:\grant\replacement-store",
        },
        identities={30: (1, b"s" * 16), 31: (1, b"x" * 16)},
        listings={
            30: [_entry("original.bin")],
            31: [_entry("replacement.bin")],
        },
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _registered_enumerate_request(
                r"C:\grant\store",
                r"C:\grant",
            ),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output)["candidates"] == [
        {"root_index": 0, "locator": ["original.bin"]}
    ]
    assert api.enumeration_calls == [30]
    assert 31 not in api.identity_calls


def test_directory_cycle_attempt_consumes_the_exact_directory_budget() -> None:
    self_link = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=".",
        relative=True,
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={(10, "self"): 20},
        final_paths={10: "C:\\"},
        identities={10: (1, b"r" * 16)},
        listings={
            10: [
                _entry(
                    "self",
                    attributes=_REPARSE_DIRECTORY,
                    tag=_SYMLINK_TAG,
                )
            ]
        },
        attributes={20: _REPARSE_DIRECTORY},
        tags={20: _SYMLINK_TAG},
        reparses={20: self_link},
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
    assert _enumeration_payload(output)["status"] == "complete"
    assert _enumeration_payload(output)["directories"] == 2
    assert api.enumeration_calls == [10]


def test_many_cycle_alias_attempts_cannot_evade_the_directory_ceiling() -> None:
    self_link = _reparse_buffer(
        tag=_SYMLINK_TAG,
        substitute=".",
        relative=True,
    )
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={
            (10, "self-one"): 20,
            (10, "self-two"): 21,
            (10, "self-three"): 22,
        },
        final_paths={10: "C:\\"},
        identities={10: (1, b"r" * 16)},
        listings={
            10: [
                _entry(
                    name,
                    attributes=_REPARSE_DIRECTORY,
                    tag=_SYMLINK_TAG,
                )
                for name in ("self-one", "self-two", "self-three")
            ]
        },
        attributes={
            20: _REPARSE_DIRECTORY,
            21: _REPARSE_DIRECTORY,
            22: _REPARSE_DIRECTORY,
        },
        tags={20: _SYMLINK_TAG, 21: _SYMLINK_TAG, 22: _SYMLINK_TAG},
        reparses={20: self_link, 21: self_link, 22: self_link},
    )
    output = io.BytesIO()

    assert (
        helper.execute_request(
            _enumerate_request(("C:\\",), max_directories=3),
            api=api,
            output=output,
        )
        == helper.COMPLETE_EXIT
    )
    assert _enumeration_payload(output)["status"] == "limit"
    assert _enumeration_payload(output)["directories"] == 3
    assert api.enumeration_calls == [10]
    assert set(api.close_calls) == {10, 20, 21}
    assert 22 not in api.identity_calls


@pytest.mark.parametrize(
    ("iterator_failure", "iterator_close_failure", "close_failure"),
    (
        (KeyboardInterrupt("private next"), None, None),
        (None, KeyboardInterrupt("private iterator close"), None),
        (None, None, KeyboardInterrupt("private handle close")),
    ),
)
def test_enumeration_cleanup_or_baseexception_emits_zero_stdout(
    iterator_failure: BaseException | None,
    iterator_close_failure: BaseException | None,
    close_failure: BaseException | None,
) -> None:
    api = ScriptedEnumerationApi(
        roots={"C:\\": 10},
        children={},
        final_paths={10: "C:\\"},
        identities={10: (1, b"r" * 16)},
        listings={10: [_entry("would-have-been.bin")]},
        iterator_failures=({} if iterator_failure is None else {10: iterator_failure}),
        iterator_close_failures=(
            {} if iterator_close_failure is None else {10: iterator_close_failure}
        ),
        close_failures=({} if close_failure is None else {10: close_failure}),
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
    assert api.close_calls[-1] == 10
    assert set(api.close_calls) == {
        10,
        *api.candidate_children.values(),
    }
    assert all(iterator.closed for iterator in api.iterators)
