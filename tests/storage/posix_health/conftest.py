from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import lab_tracker._local_store_health_helper as helper


@pytest.fixture(autouse=True)
def _isolate_helper_syscalls(monkeypatch: pytest.MonkeyPatch) -> None:
    # The helper runs in its own subprocess in production. Keep syscall fakes
    # local to that module in in-process tests too. pytest 9.2 itself uses stat,
    # fstat and access while reporting, and must never see fake descriptors or
    # incomplete stat results from these tests.
    isolated_os = SimpleNamespace(**vars(os))
    isolated_os.path = SimpleNamespace(**vars(os.path))
    monkeypatch.setattr(helper, "os", isolated_os)
