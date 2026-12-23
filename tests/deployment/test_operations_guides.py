"""Configuration, bootstrap and deployment runbooks."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lab_tracker.config import Settings
from tests.support.guides import (
    AGENT_SETUP_DOC,
    DOCS,
    fenced_blocks,
    read,
)


def test_configuration_doc_does_not_call_offline_capture_deferred() -> None:
    text = " ".join(read(DOCS / "configuration.md").split())
    assert not re.search(r"[Oo]ffline queued capture is [^.]*deferred", text)


def test_self_hosted_runbook_does_not_hard_code_compose_volume_names() -> None:
    text = read(DOCS / "self-hosted-operations.md")
    commands = "\n".join(fenced_blocks(text, "bash"))
    assert not re.search(r"\blab-tracker_(?:app_data|postgres_data)\b", commands)


def test_one_click_deploy_reads_the_first_admin_token_from_the_dashboard() -> None:
    # The blueprint keeps the token out of the browser; the runbook must not
    # promise it there or recommend first_run for the public service URL.
    text = " ".join(read(DOCS / "one-click-cloud-deploy.md").split())
    assert "LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN_DISCLOSURE=never" in text
    assert "copy the value of `LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN`" in text
    assert "already loaded on that screen" not in text
    assert "opts into first-run browser display" not in text


def test_funnel_runbook_names_what_a_public_local_instance_must_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Authentication being on is not enough in the `local` environment: viewer
    # self-registration defaults to on there, and the first-admin token is shown
    # to any peer address that looks private, which is every client behind a proxy.
    for name in (
        "LAB_TRACKER_AUTH_ENABLED",
        "LAB_TRACKER_AUTH_SECRET_KEY",
        "LAB_TRACKER_AUTH_PUBLIC_VIEWER_REGISTRATION_ENABLED",
        "LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN_DISCLOSURE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LAB_TRACKER_ENVIRONMENT", "local")
    local = Settings(_env_file=None)
    assert local.is_public_viewer_registration_enabled() is True
    assert local.effective_bootstrap_admin_token_disclosure() == "local"

    text = " ".join(read(DOCS / "self-hosted-operations.md").split())
    section = text.split("## Publishing Through Tailscale Funnel", 1)[1]
    section = section.split("### When a client cannot connect", 1)[0]
    assert "LAB_TRACKER_AUTH_PUBLIC_VIEWER_REGISTRATION_ENABLED=false" in section
    assert "LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN_DISCLOSURE=never" in section
    assert "LAB_TRACKER_AUTH_ENABLED=true" in section
    assert "Authentication being on is not enough in the `local` environment" in section


@pytest.mark.parametrize("doc", [AGENT_SETUP_DOC, DOCS / "self-hosted-operations.md"])
def test_funnel_docs_stay_within_what_the_recorded_incidents_show(doc: Path) -> None:
    # The evidence is one 502 from a stopped backend and one TLS stall whose cause
    # was not confirmed, so neither doc may present a stalled handshake as usually
    # pointing at one place.
    text = " ".join(read(doc).split())
    assert "usually pointed" not in text
    assert "usually points" not in text
    assert "maintainer's recorded" not in text
    assert "not a rule" in text
