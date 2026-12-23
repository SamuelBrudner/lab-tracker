from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import lab_tracker._local_store_health_helper as helper
from tests.storage.posix_health.helpers import environment

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="requires POSIX descriptor-relative filesystem operations",
)


def test_safe_relative_and_absolute_aliases_stay_inside_selected_grant(
    tmp_path: Path,
) -> None:
    root = tmp_path / "grant"
    destination = root / "destination"
    leaf = destination / "leaf"
    leaf.mkdir(parents=True)
    relative = root / "relative"
    absolute = root / "absolute"
    relative.symlink_to("destination", target_is_directory=True)
    absolute.symlink_to(destination, target_is_directory=True)

    assert (
        helper.main(("helper",), environment(str(relative / "leaf"), [str(root)]))
        == helper.ACCESSIBLE_EXIT
    )
    assert (
        helper.main(("helper",), environment(str(absolute / "leaf"), [str(root)]))
        == helper.ACCESSIBLE_EXIT
    )


def test_link_parent_keeps_native_post_expansion_semantics(tmp_path: Path) -> None:
    root = tmp_path / "grant"
    linked_parent = root / "nested" / "deeper"
    native_target = root / "nested" / "target"
    linked_parent.mkdir(parents=True)
    native_target.mkdir()
    link = root / "link"
    link.symlink_to("nested/deeper", target_is_directory=True)

    result = helper.main(
        ("helper",),
        environment(f"{link}/../target", [str(root)]),
    )

    assert result == helper.ACCESSIBLE_EXIT


@pytest.mark.parametrize("absolute_target", (False, True))
def test_escaping_alias_uses_only_bootstrap_and_descriptor_relative_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    absolute_target: bool,
) -> None:
    physical_root = tmp_path / "physical-grant"
    physical_root.mkdir()
    configured_root = tmp_path / "configured-grant"
    configured_root.symlink_to(physical_root, target_is_directory=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = physical_root / "escape"
    link.symlink_to(
        outside if absolute_target else "../outside",
        target_is_directory=True,
    )

    real_open = helper.os.open
    real_stat = helper.os.stat
    real_readlink = helper.os.readlink
    root_fds: list[int] = []
    calls: list[tuple[str, str, int | None]] = []

    def guarded_open(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        path_string = os.fspath(path)
        calls.append(("open", path_string, dir_fd))
        if path_string != str(configured_root) or dir_fd is not None:
            raise AssertionError("candidate or alias target reached os.open")
        fd = real_open(path_string, flags, mode, dir_fd=dir_fd)
        root_fds.append(fd)
        return fd

    def guarded_stat(
        path: str,
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        path_string = os.fspath(path)
        calls.append(("stat", path_string, dir_fd))
        is_bound_root_identity = (
            path_string == str(physical_root) and dir_fd is None and follow_symlinks
        )
        is_alias_lstat = path_string == "escape" and dir_fd in root_fds and not follow_symlinks
        if not is_bound_root_identity and not is_alias_lstat:
            raise AssertionError("alias target reached os.stat")
        return real_stat(
            path_string,
            dir_fd=dir_fd,
            follow_symlinks=follow_symlinks,
        )

    def guarded_lstat(
        path: str,
        *,
        dir_fd: int | None = None,
    ) -> os.stat_result:
        path_string = os.fspath(path)
        calls.append(("lstat", path_string, dir_fd))
        if path_string != "escape" or dir_fd not in root_fds:
            raise AssertionError("alias target reached os.lstat")
        return real_stat(path_string, dir_fd=dir_fd, follow_symlinks=False)

    def guarded_access(
        path: str,
        mode: int,
        *,
        dir_fd: int | None = None,
        effective_ids: bool = False,
        follow_symlinks: bool = True,
    ) -> bool:
        path_string = os.fspath(path)
        calls.append(("access", path_string, dir_fd))
        if (
            path_string != "."
            or mode != os.X_OK
            or dir_fd not in root_fds
            or not effective_ids
            or not follow_symlinks
        ):
            raise AssertionError("alias target reached os.access")
        return True

    def guarded_realpath(
        path: str,
        *,
        strict: bool = False,
    ) -> str:
        path_string = os.fspath(path)
        calls.append(("realpath", path_string, None))
        if path_string != str(configured_root) or strict:
            raise AssertionError("candidate or alias target reached realpath")
        return str(physical_root)

    def guarded_readlink(
        path: str,
        *,
        dir_fd: int | None = None,
    ) -> str:
        path_string = os.fspath(path)
        calls.append(("readlink", path_string, dir_fd))
        if path_string != "escape" or dir_fd not in root_fds:
            raise AssertionError("alias target reached readlink")
        return real_readlink(path_string, dir_fd=dir_fd)

    guarded_path_module = SimpleNamespace(**vars(os.path))
    guarded_path_module.realpath = guarded_realpath
    guarded_os_module = SimpleNamespace(**vars(os))
    guarded_os_module.open = guarded_open
    guarded_os_module.stat = guarded_stat
    guarded_os_module.lstat = guarded_lstat
    guarded_os_module.access = guarded_access
    guarded_os_module.readlink = guarded_readlink
    guarded_os_module.path = guarded_path_module
    monkeypatch.setattr(helper, "os", guarded_os_module)

    result = helper.main(
        ("helper",),
        environment(str(configured_root / "escape"), [str(configured_root)]),
    )

    assert result == helper.DENIED_EXIT
    assert [call[:2] for call in calls] == [
        ("open", str(configured_root)),
        ("access", "."),
        ("realpath", str(configured_root)),
        ("stat", str(physical_root)),
        ("stat", "escape"),
        ("readlink", "escape"),
    ]


def test_absolute_alias_cannot_switch_to_a_broader_overlapping_grant(
    tmp_path: Path,
) -> None:
    narrow = tmp_path / "grant"
    broader_only = tmp_path / "broader-only"
    narrow.mkdir()
    broader_only.mkdir()
    link = narrow / "escape"
    link.symlink_to(broader_only, target_is_directory=True)

    result = helper.main(
        ("helper",),
        environment(str(link), [str(tmp_path), str(narrow)]),
    )

    assert result == helper.DENIED_EXIT


def test_operator_root_alias_is_a_trusted_bootstrap(tmp_path: Path) -> None:
    physical = tmp_path / "physical"
    child = physical / "child"
    child.mkdir(parents=True)
    configured = tmp_path / "configured"
    configured.symlink_to(physical, target_is_directory=True)

    result = helper.main(
        ("helper",),
        environment(str(configured / "child"), [str(configured)]),
    )

    assert result == helper.ACCESSIBLE_EXIT


def test_absolute_alias_may_use_the_bound_resolved_root_spelling(
    tmp_path: Path,
) -> None:
    physical = tmp_path / "physical"
    target = physical / "target"
    target.mkdir(parents=True)
    absolute_alias = physical / "absolute-alias"
    absolute_alias.symlink_to(target, target_is_directory=True)
    configured = tmp_path / "configured"
    configured.symlink_to(physical, target_is_directory=True)

    result = helper.main(
        ("helper",),
        environment(str(configured / "absolute-alias"), [str(configured)]),
    )

    assert result == helper.ACCESSIBLE_EXIT


@pytest.mark.parametrize("component_name", ("parent", "store"))
@pytest.mark.parametrize("swap_before_open", (True, False))
def test_intermediate_component_replacement_never_traverses_outside(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    component_name: str,
    swap_before_open: bool,
) -> None:
    root = tmp_path / "grant"
    parent = root / "parent"
    store = parent / "store"
    leaf = store / "leaf"
    leaf.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_target = outside / f"{component_name}-target"
    if component_name == "parent":
        (outside_target / "store" / "leaf").mkdir(parents=True)
        raced_path = parent
        moved = root / "retained-parent"
    else:
        (outside_target / "leaf").mkdir(parents=True)
        raced_path = store
        moved = parent / "retained-store"

    retained_identities = {
        path.name: (path.stat().st_dev, path.stat().st_ino) for path in (parent, store, leaf)
    }
    outside_identities = {
        (path.stat().st_dev, path.stat().st_ino)
        for path in (outside_target, *outside_target.rglob("*"))
        if path.is_dir()
    }
    real_open = helper.os.open
    swapped = False
    successful_component_opens: list[tuple[str, tuple[int, int]]] = []

    def racing_open(
        path: str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped
        path_string = os.fspath(path)
        if path_string == component_name and not swapped and swap_before_open:
            swapped = True
            raced_path.rename(moved)
            raced_path.symlink_to(outside_target, target_is_directory=True)
        fd = real_open(path_string, flags, mode, dir_fd=dir_fd)
        metadata = os.fstat(fd)
        identity = (metadata.st_dev, metadata.st_ino)
        if identity in outside_identities:
            os.close(fd)
            raise AssertionError("an outside directory was opened")
        if dir_fd is not None:
            successful_component_opens.append((path_string, identity))
        if path_string == component_name and not swapped:
            swapped = True
            raced_path.rename(moved)
            raced_path.symlink_to(outside_target, target_is_directory=True)
        return fd

    monkeypatch.setattr(helper.os, "open", racing_open)

    result = helper.main(
        ("helper",),
        environment(str(leaf), [str(root)]),
    )

    expected = helper.DENIED_EXIT if swap_before_open else helper.ACCESSIBLE_EXIT
    assert result == expected
    assert swapped is True
    assert not ({identity for _, identity in successful_component_opens} & outside_identities)
    if swap_before_open:
        assert component_name not in {path for path, _identity in successful_component_opens}
    else:
        assert successful_component_opens == [
            ("parent", retained_identities["parent"]),
            ("store", retained_identities["store"]),
            ("leaf", retained_identities["leaf"]),
        ]
