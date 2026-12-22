"""Archiving a demo person by sign-in id (integrations/erpnext_demo_people.py).

The demo app's hourly run (``/archive-ended``, signed by the site, naming
nobody) and the demo admin console (``/archive`` with ``{"subject": ...}``),
held to the vector both sides test against, byte for byte.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import JtiLedger
from openexecutive.integrations import erpnext_demo_people as dp
from openexecutive.people import registry
from openexecutive.people import store as people_store

OWNER = "pat@example.com"
VECTOR_FILE = Path(__file__).parents[1] / "fixtures" / "erpnext" / "demo_people_archive_vector.json"
VECTOR = json.loads(VECTOR_FILE.read_text(encoding="utf-8"))
SUBJECT = VECTOR["request"]["subject"]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class _Site:
    def __init__(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.public_keys = f"k1:{_b64url(public)}"

    def sign(self, body: bytes, *, aud: str, sub: str) -> str:
        now = int(time.time())
        claims = {
            "aud": aud, "body": hashlib.sha256(body).hexdigest(), "exp": now + 60, "iat": now,
            "jti": secrets.token_urlsafe(18), "kid": "k1", "sub": sub,
        }
        signing_input = "v1." + _b64url(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
        return f"{signing_input}.{_b64url(self.key.sign(signing_input.encode('ascii')))}"


def _set(person_id: int, **columns: Any) -> None:
    with people_store._get_conn() as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE people SET {column} = ? WHERE id = ?", (value, person_id))  # noqa: S608 — test columns


def _ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _people_rows() -> list[tuple[Any, ...]]:
    with people_store._get_conn() as conn:
        return [tuple(r) for r in conn.execute("SELECT * FROM people ORDER BY id")]


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    monkeypatch.setattr(people_store, "DB_PATH", tmp_path / "people.db")
    people_store.initialize_db()
    registry.invalidate()
    signer = _Site()
    monkeypatch.setenv("ERPNEXT_PANEL_PUBLIC_KEYS", signer.public_keys)
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "90")
    monkeypatch.setattr(dp, "_ledger", JtiLedger())
    audited: list[tuple[str, dict[str, Any], str]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda event, summary, **kw: audited.append((event, kw.get("details") or {}, f"{summary} {kw}")),
    )
    principal = people_store.upsert_person(full_name="Pat Owner", is_principal=True, email=OWNER)
    app = FastAPI()
    app.include_router(dp.router)
    yield SimpleNamespace(client=TestClient(app), signer=signer, audited=audited, principal=principal)


def _post(site: SimpleNamespace, route: str, payload: Any = None, *, raw: bytes | None = None,
          aud: str | None = None, sub: str | None = None, token: str | None = None) -> Any:
    body = raw if raw is not None else json.dumps(payload if payload is not None else {"subject": SUBJECT}).encode()
    path = dp.ENDED_PATH if route == "ended" else dp.ARCHIVE_PATH
    audience = aud or (dp.ENDED_AUDIENCE if route == "ended" else dp.ARCHIVE_AUDIENCE)
    subject = sub if sub is not None else ("" if route == "ended" else OWNER)
    signed = token or site.signer.sign(body, aud=audience, sub=subject)
    return site.client.post(path, content=body, headers={"content-type": "application/json", dp.ASSERTION_HEADER: signed})


def _person(site: SimpleNamespace, case: str, subject: str = SUBJECT) -> int | None:
    """One person as the vector's case describes them, holding ``subject``."""
    if case.startswith("nobody"):
        return None
    if case.startswith("the account owner"):
        pid = site.principal
        _set(pid, directory_managed=1, directory_demo=1, directory_subject=subject)
        return int(pid)
    pid = people_store.upsert_person(full_name="Vic Visitor", email=f"{subject[:8]}@example.com")
    _set(pid, directory_managed=1, directory_subject=subject)
    if "not a demo person" in case or "wasn't a demo person" in case:
        _set(pid, directory_demo=0)
    else:
        _set(pid, directory_demo=1)
    if "archived" in case:
        _set(pid, archived=1)
    for days in (8, 7, 6):
        if f"suspended {days} days" in case or f"suspended exactly {days} days" in case:
            _set(pid, suspended=1, suspended_by="directory", suspended_at=_ago(days))
    return int(pid)


def test_the_vector_is_the_agreed_copy() -> None:
    plain = VECTOR_FILE.read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(plain).hexdigest() == "39932cb11871eee7e14f519aca357bb7ad90729ff62e4eea93ae8c436410263c"


def test_this_side_holds_the_vectors_names() -> None:
    assert (VECTOR["ended"]["path"], VECTOR["ended"]["audience"]) == (dp.ENDED_PATH, dp.ENDED_AUDIENCE)
    assert (VECTOR["console"]["path"], VECTOR["console"]["audience"]) == (dp.ARCHIVE_PATH, dp.ARCHIVE_AUDIENCE)
    assert VECTOR["ended"]["min_suspended_days"] == dp.ENDED_AFTER_DAYS
    assert dp._subject(VECTOR["request_bytes"].encode()) == SUBJECT
    assert dp._SUBJECT_RE.pattern == VECTOR["subject_pattern"].strip("^$")


@pytest.mark.parametrize("route", ["ended", "console"])
@pytest.mark.parametrize("case", VECTOR["cases"], ids=lambda c: c["person"])
def test_every_case_of_the_vector(site: SimpleNamespace, case: dict[str, str], route: str) -> None:
    pid = _person(site, case["person"])
    resp = _post(site, route)
    assert resp.status_code == 200
    expected = case[route]
    assert resp.json() == {"result": expected}
    assert expected in VECTOR[route]["results"]
    if pid is not None:
        person = people_store.get_person(pid)
        assert person is not None
        assert person.archived == (expected in ("archived", "already") or "archived" in case["person"])
    archived_rows = [d for e, d, _ in site.audited if e == "demo_person_archived"]
    if expected == "archived":
        assert archived_rows == [{"person_id": pid, "by": "hourly_run" if route == "ended" else "console"}]
    else:
        assert archived_rows == []


def test_the_audit_names_the_person_by_number_only(site: SimpleNamespace) -> None:
    _person(site, "demo, directory-managed, suspended 8 days")
    refused = _person(site, "directory-managed, not a demo person", subject="b" * 36)
    assert _post(site, "ended").json() == {"result": "archived"}
    assert _post(site, "ended", {"subject": "b" * 36}).json() == {"result": "refused"}
    assert [e for e, _, _ in site.audited] == ["demo_person_archived", "demo_person_archive_refused"]
    assert site.audited[1][1] == {"person_id": refused, "by": "hourly_run"}
    for _, _, text in site.audited:
        assert SUBJECT not in text and "b" * 36 not in text and "@example.com" not in text and "Vic" not in text


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b"{}", json.dumps({"subject": ""}).encode(), json.dumps({"subject": "a b"}).encode(),
    json.dumps({"subject": "x" * 65}).encode(), json.dumps({"subject": 7}).encode(),
    json.dumps({"subject": SUBJECT, "email": "vic@example.com"}).encode(),
    json.dumps({"subject": SUBJECT, "extra": 1}).encode(),
])
@pytest.mark.parametrize("route", ["ended", "console"])
def test_anything_but_exactly_a_subject_is_a_400(site: SimpleNamespace, body: bytes, route: str) -> None:
    if route == "console" and b"subject" not in body:
        pytest.skip("the console's email form answers as before")
    pid = _person(site, "demo, directory-managed, suspended 8 days")
    assert _post(site, route, raw=body).status_code == 400
    person = people_store.get_person(pid or 0)
    assert person is not None and not person.archived


def test_the_ended_route_is_signed_by_the_site_naming_nobody(site: SimpleNamespace) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")
    assert _post(site, "ended", sub=OWNER).status_code == 401
    assert _post(site, "ended", token="v1.bad.token").status_code == 401
    person = people_store.get_person(pid or 0)
    assert person is not None and not person.archived


def test_an_assertion_for_one_route_is_refused_at_the_other(site: SimpleNamespace) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")
    assert _post(site, "ended", aud=dp.ARCHIVE_AUDIENCE).status_code == 401
    assert _post(site, "console", aud=dp.ENDED_AUDIENCE, sub="").status_code == 401
    # A replay, and a changed body.
    body = json.dumps({"subject": SUBJECT}).encode()
    token = site.signer.sign(body, aud=dp.ENDED_AUDIENCE, sub="")
    other = json.dumps({"subject": "c" * 36}).encode()
    assert _post(site, "ended", raw=other, token=token).status_code == 401
    assert _post(site, "ended", raw=body, token=token).json() == {"result": "archived"}
    assert _post(site, "ended", raw=body, token=token).status_code == 401
    person = people_store.get_person(pid or 0)
    assert person is not None and person.archived


def test_a_row_that_changes_between_the_read_and_the_write_is_not_archived(
    site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")
    assert pid is not None
    real = people_store.archive_ended_demo_person

    def changed_first(person_id: int, **kw: Any) -> bool:
        # Restored and no longer demo, after the route read the row.
        _set(person_id, suspended=0, suspended_at=None, directory_demo=0)
        return real(person_id, **kw)

    monkeypatch.setattr(people_store, "archive_ended_demo_person", changed_first)
    assert _post(site, "ended").json() == {"result": "refused"}
    person = people_store.get_person(pid)
    assert person is not None and not person.archived


@pytest.mark.parametrize("value", [None, "", "not a date"])
def test_a_missing_or_unreadable_suspension_date_is_too_early(site: SimpleNamespace, value: str | None) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")
    _set(pid, suspended_at=value)
    assert _post(site, "ended").json() == {"result": "too_early"}


def test_only_the_right_person_changes(site: SimpleNamespace) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")
    namesake = people_store.upsert_person(full_name="Vic Visitor", email="vic.other@example.com")
    _set(namesake, directory_managed=1, directory_demo=1, directory_subject="d" * 36, suspended=1,
         suspended_at=_ago(30))
    old = people_store.upsert_person(full_name="Ann Earlier", email="ann@example.com")
    _set(old, archived=1, directory_demo=1)
    live = people_store.upsert_person(full_name="Ann Again", email="ann.live@example.com")
    _set(live, directory_managed=1, directory_demo=1, directory_subject="e" * 36)
    with people_store._get_conn() as conn:  # the same address on an archived and an active row
        conn.execute("UPDATE people SET email = 'ann@example.com' WHERE id = ?", (live,))
    before = {r[0]: r for r in _people_rows()}
    assert _post(site, "ended").json() == {"result": "archived"}
    after = {r[0]: r for r in _people_rows()}
    assert {i for i in before if before[i] != after[i]} == {pid}


def test_a_failed_clearing_still_archives_and_the_daily_run_has_them(
    site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")

    def broken(*_a: Any, **_k: Any) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("openexecutive.audit.text_retention.clear_person", broken)
    assert _post(site, "ended").json() == {"result": "archived"}
    # The daily run clears every archived person's rows the archive missed.
    with people_store._get_conn() as conn:
        assert (pid,) in [tuple(r) for r in conn.execute("SELECT id FROM people WHERE archived = 1")]


def test_someone_linked_again_after_the_archive_is_found_live_first(site: SimpleNamespace) -> None:
    gone = _person(site, "demo, directory-managed, suspended 8 days")
    assert _post(site, "ended").json() == {"result": "archived"}
    back = people_store.upsert_person(full_name="Vic Back", email="vic.back@example.com")
    _set(back, directory_demo=1)
    people_store.link_directory(back, SUBJECT)
    assert _post(site, "ended").json() == {"result": "too_early"}
    for pid, archived in ((gone, True), (back, False)):
        person = people_store.get_person(pid or 0)
        assert person is not None and person.archived is archived


@pytest.mark.parametrize("case", VECTOR["cases"], ids=lambda c: c["person"])
def test_under_a_hold_the_ended_route_changes_nothing_for_anyone(
    site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, case: dict[str, str]
) -> None:
    _person(site, case["person"])
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    before = _people_rows()
    assert _post(site, "ended").json() == {"result": VECTOR["ended"]["results"][-1]} == {"result": "on_hold"}
    assert _people_rows() == before and site.audited == []
    # With the hold gone, the same request answers as the vector says.
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "90")
    assert _post(site, "ended").json() == {"result": case["ended"]}


def test_a_hold_that_cant_be_read_holds(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = _person(site, "demo, directory-managed, suspended 8 days")

    def broken() -> bool:
        raise RuntimeError("settings")

    monkeypatch.setattr("openexecutive.audit.text_retention.on_hold", broken)
    assert _post(site, "ended").json() == {"result": "on_hold"}
    person = people_store.get_person(pid or 0)
    assert person is not None and not person.archived


def test_the_console_still_archives_under_a_hold(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = _person(site, "demo, directory-managed, active")
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    assert _post(site, "console").json() == {"result": "archived"}
    person = people_store.get_person(pid or 0)
    assert person is not None and person.archived


def test_the_console_email_form_is_unchanged(site: SimpleNamespace) -> None:
    pid = _person(site, "demo, directory-managed, active")
    resp = _post(site, "console", {"email": f"{SUBJECT[:8]}@example.com"})
    assert (resp.status_code, resp.json()) == (200, {"archived": True})
    assert _post(site, "console", {"email": "ghost@example.com"}).status_code == 404
    person = people_store.get_person(pid or 0)
    assert person is not None and person.archived


def test_the_ended_route_passes_the_shared_secret_gate_on_its_own_signature() -> None:
    from openexecutive.api import main

    assert dp.ENDED_PATH in main._UNAUTHENTICATED_PATHS
    assert main._webhook_verifies_its_caller(dp.ENDED_PATH)
