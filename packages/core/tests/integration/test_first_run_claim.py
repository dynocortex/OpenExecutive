"""Who may set up an install nobody owns yet (``chat._may_claim``).

Until there is a principal, every "the owner's, or anyone while unclaimed"
route (onboarding, workspace, resume, People edits, …) goes through
``chat._caller_is_principal_or_unclaimed``. Only two kinds of caller may claim:
one that names no one and is trusted to (the signed operator, a request that
passed the shared secret, local login), and someone signed in whose address
is in the API's ALLOWED_EMAILS. Never someone only on the roster or in the
directory, never a host origin, never a service; with ALLOWED_EMAILS unset on
the API, nobody signed in may, and the refusal names ``openexecutive
principal``.
"""
from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from openexecutive.api.routes.chat import CLAIM_HINT, log_claim_rule
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from tests.legacy_rows import archive_the_principal

from .principal_gate_support import EMAILS, app_client, headers
from .test_onboarding_owner_only import setup  # noqa: F401 (a fixture)

START = "/onboard/interview/start"


def _unclaimed(setup: dict[str, Any]) -> None:  # noqa: F811
    archive_the_principal(setup["ids"]["principal"])
    people_registry.invalidate()


def _start(client: TestClient, extra: dict[str, str]) -> Any:
    return client.post(START, data={"description": ""}, headers=extra)


@pytest.fixture(autouse=True)
def _no_allowed_emails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOWED_EMAILS", raising=False)
    monkeypatch.delenv("BACKEND_SHARED_SECRET", raising=False)
    monkeypatch.delenv("OE_LOCAL_LOGIN", raising=False)


@pytest.mark.parametrize("signed", [False, True])
def test_someone_on_allowed_emails_may_claim(
    setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch, signed: bool,  # noqa: F811
) -> None:
    _unclaimed(setup)
    monkeypatch.setenv("ALLOWED_EMAILS", f"x@else.example, {EMAILS['stranger']}")
    client = app_client(monkeypatch, signed=signed)
    r = _start(client, headers(signed, "stranger", "POST", START))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("who", ["teammate", "demo"])
def test_someone_only_on_the_roster_may_not(
    setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch, signed: bool, who: str,  # noqa: F811
) -> None:
    _unclaimed(setup)
    monkeypatch.setenv("ALLOWED_EMAILS", "owner@else.example")
    client = app_client(monkeypatch, signed=signed)
    r = _start(client, headers(signed, who, "POST", START))
    assert r.status_code == 403
    # A demo person meets the demo gate's refusal first.
    if who == "teammate":
        assert r.json()["detail"] == CLAIM_HINT


def test_only_an_exact_address_counts(setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _unclaimed(setup)
    domain = EMAILS["stranger"].split("@")[1]
    monkeypatch.setenv("ALLOWED_EMAILS", f"*@{domain},@{domain},{domain}")
    client = app_client(monkeypatch, signed=True)
    assert _start(client, headers(True, "stranger", "POST", START)).status_code == 403


@pytest.mark.parametrize("signed", [False, True])
def test_with_no_allowed_emails_on_the_api_nobody_signed_in_may(
    setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch, signed: bool,  # noqa: F811
) -> None:
    _unclaimed(setup)
    client = app_client(monkeypatch, signed=signed)
    for who in ("stranger", "teammate"):
        r = _start(client, headers(signed, who, "POST", START))
        assert r.status_code == 403, who
        assert "openexecutive principal" in r.json()["detail"]


def test_the_signed_operator_may(setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _unclaimed(setup)
    client = app_client(monkeypatch, signed=True)
    assert _start(client, headers(True, "operator", "POST", START)).status_code == 200


def test_no_caller_may_with_the_shared_secret_and_not_without(
    setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    _unclaimed(setup)
    # Open mode: anyone who reaches the API sends no header.
    client = app_client(monkeypatch, signed=False)
    r = _start(client, {})
    assert r.status_code == 403 and r.json()["detail"] == CLAIM_HINT
    secret = "s" * 32  # gitleaks:allow
    monkeypatch.setenv("BACKEND_SHARED_SECRET", secret)
    client = app_client(monkeypatch, signed=False)
    assert _start(client, {"x-api-key": secret}).status_code == 200


def test_a_host_origin_may_not(setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _unclaimed(setup)
    monkeypatch.setenv("ALLOWED_EMAILS", EMAILS["stranger"])
    client = app_client(monkeypatch, signed=False)
    r = _start(client, {"x-caller-email": EMAILS["stranger"], "x-caller-surface": "host"})
    assert r.status_code == 403


def test_an_unreadable_roster_refuses(setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _unclaimed(setup)
    monkeypatch.setenv("ALLOWED_EMAILS", EMAILS["stranger"])

    def boom() -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(people_store, "find_principal_person", boom)
    client = app_client(monkeypatch, signed=False)
    assert _start(client, {"x-caller-email": EMAILS["stranger"]}).status_code == 403


def test_an_install_with_an_owner_is_unchanged(setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    # Not on ALLOWED_EMAILS, and it doesn't matter: the owner is the owner.
    client = app_client(monkeypatch, signed=True)
    assert _start(client, headers(True, "principal", "POST", START)).status_code == 200
    r = _start(client, headers(True, "teammate", "POST", START))
    assert r.status_code == 403 and r.json()["detail"] != CLAIM_HINT


def test_startup_says_who_may_claim(setup: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    from openexecutive.api.routes import chat as chat_route

    said: list[str] = []
    monkeypatch.setattr(chat_route.logger, "warning", lambda msg, *a: said.append(msg % a))
    log_claim_rule()
    assert said == []
    _unclaimed(setup)
    log_claim_rule()
    assert "ALLOWED_EMAILS is unset on the API" in said[-1]
    monkeypatch.setenv("ALLOWED_EMAILS", "a@b.example,c@d.example")
    log_claim_rule()
    assert "2 address(es) in ALLOWED_EMAILS" in said[-1]
