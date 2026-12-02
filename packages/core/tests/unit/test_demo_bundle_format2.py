# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""The demo bundle's format 2 (cli/demo_reset.py): the demo parties'
fictional correspondents, as the shared vector has them, loaded as the
principal's contacts with dates only, replaced every night, and every
refused entry refusing the whole bundle."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.cli import demo_reset as dr

from .test_demo_reset import COMPANY, _bundle, _count, _person, env  # noqa: F401

VECTOR = json.loads((Path(__file__).parents[1] / "fixtures" / "demo_bundle_format2_vector.json").read_text("utf8"))
EXAMPLE = VECTOR["example"]
MADE = datetime.fromisoformat(EXAMPLE["bundle.json"]["made_at"])


def test_the_vector_is_the_agreed_contract() -> None:
    assert (VECTOR["format"], VECTOR["format_version"]) == (dr.BUNDLE_FORMAT, dr.BUNDLE_FORMAT_VERSION)
    assert VECTOR["files"] == [*dr.BUNDLE_FILES, dr.CORRESPONDENTS_FILE]
    assert VECTOR["correspondents"]["max"] == dr.CORRESPONDENTS_MAX
    rows = dr.check_correspondents(EXAMPLE["correspondents.yaml"], MADE, set())
    assert [(r.full_name, r.email) for r in rows] == [
        ("Lorraine Castillo", "lorraine.castillo@metrotransit.example"),
        ("Marcus Bell", "marcus.bell@harborelectric.example"),
    ]


@pytest.mark.parametrize("case", VECTOR["refused"], ids=lambda c: c["case"])
def test_every_refused_case_refuses(case: dict[str, Any]) -> None:
    entries = case["entries"] if "entries" in case else [case["entry"]]
    with pytest.raises(dr.BundleError):
        dr.check_correspondents({"correspondents": entries}, MADE, set())


def test_more_than_the_cap_or_another_key_refuses() -> None:
    one = EXAMPLE["correspondents.yaml"]["correspondents"][1]
    many = [{**one, "email": f"p{i}@harborelectric.example"} for i in range(dr.CORRESPONDENTS_MAX + 1)]
    for raw in ({"correspondents": many}, {"correspondents": [one], "notes": []}, [one]):
        with pytest.raises(dr.BundleError):
            dr.check_correspondents(raw, MADE, set())


def test_a_kept_persons_name_refuses() -> None:
    with pytest.raises(dr.BundleError, match="keeps"):
        dr.check_correspondents(EXAMPLE["correspondents.yaml"], MADE, {dr._name_key("Marcus Bell")})


def test_dates_compare_with_made_ats_utc_day() -> None:
    # made_at late on Dec 1 in New York is Dec 2 in UTC: a meeting on Dec 2 is in range.
    late = datetime.fromisoformat("2026-12-01T22:30:00-05:00")
    entry = {"full_name": "Ann Same", "email": "ann@metrotransit.example", "last_met_at": "2026-12-02",
             "next_meeting_at": "2026-12-02"}
    assert dr.check_correspondents({"correspondents": [entry]}, late, set())


def _v2(root: Path, correspondents: Any = None) -> Path:
    return _bundle(
        root,
        **{
            "bundle.json": {**EXAMPLE["bundle.json"], "company": COMPANY},
            "correspondents.yaml": correspondents if correspondents is not None else EXAMPLE["correspondents.yaml"],
        },
    )


def _contacts(db: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(str(db)) as conn:
        return sorted(conn.execute("SELECT full_name, email FROM people WHERE kind = 'contact'").fetchall())


async def test_a_version_2_bundle_loads_and_replaces_the_correspondents(env: SimpleNamespace) -> None:
    from openexecutive.people import contact_notes
    from openexecutive.people import store as people_store

    _person("Pat Principal", principal=True)
    kept = people_store.upsert_person(full_name="Real Client", email="client@realco.com", kind="contact")
    summary = await dr.demo_reset(_v2(env.tmp), env.settings)
    assert summary["correspondents_seeded"] == 2
    assert _contacts(env.db) == [
        ("Lorraine Castillo", "lorraine.castillo@metrotransit.example"),
        ("Marcus Bell", "marcus.bell@harborelectric.example"),
        ("Real Client", "client@realco.com"),
    ]
    lorraine = people_store.find_person_by_address("lorraine.castillo@metrotransit.example", include_contacts=True)
    assert lorraine is not None
    note = contact_notes.get(int(lorraine.id))
    assert note is not None and (note.last_emailed_at, note.next_meeting_at, note.emailed_count) == (
        "2026-11-27", "2026-12-09", 6)
    assert note.note == "" and note.next_meeting_title == ""
    # A party link set by hand on a correspondent goes with them.
    with sqlite3.connect(str(env.db)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS party_links (person_id INTEGER, key TEXT, party_type TEXT, party_name TEXT,"
            " title TEXT, answer TEXT, answered_at TEXT, stale_since TEXT)"
        )
        conn.execute("INSERT INTO party_links VALUES (1, ?, 'Customer', 'Metro', 'Metro', 'hand', 'now', NULL)",
                     (f"contact:{lorraine.id}",))
    (env.tmp / "bundle").rename(env.tmp / "first")
    await dr.demo_reset(_v2(env.tmp), env.settings)
    assert len(_contacts(env.db)) == 3  # replaced, not added
    assert _count(env.db, "SELECT COUNT(*) FROM party_links WHERE key = ?", f"contact:{lorraine.id}") == 0
    assert _count(env.db, "SELECT COUNT(*) FROM contact_notes WHERE person_id = ?", lorraine.id) == 0
    assert people_store.get_person(kept) is not None


async def test_a_bad_correspondent_changes_nothing(env: SimpleNamespace) -> None:
    _person("Pat Principal", principal=True)
    fictional = _person("Old Head")
    bad = {"correspondents": [{"full_name": "Ann Real", "email": "ann@metrotransit.test", "last_met_at": "2026-11-20"}]}
    with pytest.raises(dr.BundleError, match=".example"):
        await dr.demo_reset(_v2(env.tmp, bad), env.settings)
    assert _count(env.db, "SELECT COUNT(*) FROM people WHERE id = ?", fictional) == 1


async def test_version_2_needs_the_file_and_version_1_refuses_it(env: SimpleNamespace) -> None:
    _person("Pat Principal", principal=True)
    without = _bundle(env.tmp, **{"bundle.json": {**EXAMPLE["bundle.json"], "company": COMPANY}})
    with pytest.raises(dr.BundleError, match="version 2 bundle has"):
        await dr.demo_reset(without, env.settings)
    (env.tmp / "bundle").rename(env.tmp / "first")
    v1 = _bundle(env.tmp, **{"correspondents.yaml": EXAMPLE["correspondents.yaml"]})
    with pytest.raises(dr.BundleError, match="version 2's"):
        await dr.demo_reset(v1, env.settings)


@pytest.mark.parametrize("name", [
    "Jane Doe\u3164", "Ja\u115fne Doe", "Jane\u034f Doe", "Jane Doe\ufe0f", "\uff2aane Doe", "J\u0430ne Doe",
    "\u3164\u3164", "\u2800\u2800", "J" + "\u0301" * 3 + "ane", "<img src=x onerror=1>",
    "Jane Doe\u180b", "Jane Doe\u17b5", "\u0301\u0301Jane", "J\u0251ne Doe", "Jane D\u0131e", "\u1d00na",
    "\u01c0\u01c0", "O\ua78cBrien", "Jane Doe 2", "Ann & Co", "\u0138ate",
])
def test_lookalike_blank_or_markup_names_refuse(name: str) -> None:
    entry = {"full_name": name, "email": "ann@metrotransit.example", "last_met_at": "2026-11-20"}
    with pytest.raises(dr.BundleError):
        dr.check_correspondents({"correspondents": [entry]}, MADE, set())


@pytest.mark.parametrize("bad", ["2026-W48-3", "20261202  ", "2026-1-2 "])
def test_only_calendar_dates_pass(bad: str) -> None:
    entry = {"full_name": "Ann Date", "email": "ann@metrotransit.example", "last_met_at": bad}
    with pytest.raises(dr.BundleError):
        dr.check_correspondents({"correspondents": [entry]}, MADE, set())


async def test_a_bundle_from_the_future_is_refused(env: SimpleNamespace) -> None:
    _person("Pat Principal", principal=True)
    future = {**EXAMPLE["bundle.json"], "company": COMPANY, "made_at": "2099-01-01T00:00:00+00:00"}
    with pytest.raises(dr.BundleError, match="future"):
        await dr.demo_reset(_bundle(env.tmp, **{"bundle.json": future,
                                               "correspondents.yaml": EXAMPLE["correspondents.yaml"]}), env.settings)


def test_a_made_at_at_the_end_of_time_refuses() -> None:
    entry = {"full_name": "Ann End", "email": "ann@metrotransit.example", "last_met_at": "2026-11-20"}
    with pytest.raises(dr.BundleError):
        dr.check_correspondents({"correspondents": [entry]}, datetime.fromisoformat("9999-12-31T23:59:59-05:00"), set())


def test_real_names_with_accents_pass() -> None:
    for name in ("Zo\u00eb O'Brien-Smith", "\u0141ukasz Nowak", "Nguy\u1ec5n V\u0103n An", "J. R. Ewing, Jr."):
        entry = {"full_name": name, "email": "ann@metrotransit.example", "last_met_at": "2026-11-20"}
        assert dr.check_correspondents({"correspondents": [entry]}, MADE, set()), name


def test_a_correspondent_address_is_never_a_known_sender(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.integrations import email_poller
    from openexecutive.people import store as people_store

    monkeypatch.setenv("DEMO_RESET_COMPANY", COMPANY)
    _person("Pat Principal", principal=True)
    people_store.upsert_person(full_name="Lorraine Castillo", email="lorraine.castillo@metrotransit.example",
                               kind="contact")
    people_store.upsert_person(full_name="Real Client", email="client@realco.com", kind="contact")
    address = "lorraine.castillo@metrotransit.example"
    # On every path: a source's hold, the mailbox turn's contact and its privacy.
    assert email_poller._is_contact(address) is False
    assert email_poller._contact_of(address) is None
    assert email_poller._contact_of("Lorraine.Castillo@MetroTransit.Example") is None
    assert email_poller._private_to_principal_mail(address, "") is False
    assert email_poller._contact_of("client@realco.com") is not None
    # Roster requests judge it the same way: a request from it stays a stranger's.
    from openexecutive.people.roster_requests import resolves_now

    assert resolves_now(SimpleNamespace(channel="email", channel_ref=address)) is None  # type: ignore[arg-type]
    # Off a demo install, a .example address is an ordinary one.
    monkeypatch.delenv("DEMO_RESET_COMPANY")
    assert email_poller._contact_of(address) is not None


def test_a_principal_or_a_contact_with_a_real_address_is_never_fictional(env: SimpleNamespace) -> None:
    from openexecutive.people import store as people_store

    real = people_store.upsert_person(full_name="Real Client", email="client@realco.com", kind="contact")
    team = people_store.upsert_person(full_name="Ex Ample", email="ex@demo.example")
    fake = people_store.upsert_person(full_name="Fake Corr", email="fake@metro.example", kind="contact")
    pasted = people_store.upsert_person(full_name="Two Pasted", email="real@gmail.com,x@y.example", kind="contact")
    double = people_store.upsert_person(full_name="Double At", email="a@b@c.example", kind="contact")
    with sqlite3.connect(str(env.db)) as conn:
        fictional = {r[0] for r in conn.execute(f"SELECT id FROM people WHERE {dr.FICTIONAL_PEOPLE}")}  # noqa: S608
    assert fake in fictional and real not in fictional and team not in fictional
    assert pasted not in fictional and double not in fictional


async def test_the_principals_notes_on_demo_directory_people_stay(env: SimpleNamespace) -> None:
    from openexecutive.people import contact_notes

    _person("Pat Principal", principal=True)
    visitor = _person("Vic Visitor", directory=True, demo=True)
    contact_notes.put_owner_note(visitor, "Runs the Denver branch")
    await dr.demo_reset(_v2(env.tmp), env.settings)
    note = contact_notes.get(visitor)
    assert note is not None and note.note == "Runs the Denver branch"


async def test_a_correspondent_on_a_kept_persons_address_is_skipped(env: SimpleNamespace) -> None:
    from openexecutive.people import store as people_store

    _person("Pat Principal", principal=True)
    # A team member who happens to have Marcus's address, and an alias with Lorraine's.
    team = people_store.upsert_person(full_name="Team Mate", email="marcus.bell@harborelectric.example")
    real = people_store.upsert_person(full_name="Real Client", email="client@realco.com", kind="contact")
    people_store.add_person_email(real, "lorraine.castillo@metrotransit.example")
    summary = await dr.demo_reset(_v2(env.tmp), env.settings)
    assert (summary["correspondents_seeded"], summary["correspondents_skipped"]) == (0, 2)
    with sqlite3.connect(str(env.db)) as conn:
        holders = conn.execute(
            "SELECT COUNT(*) FROM people WHERE email = 'marcus.bell@harborelectric.example'"
        ).fetchone()[0]
    assert holders == 1 and people_store.get_person(team) is not None


async def test_a_correspondent_on_or_under_a_kept_persons_domain_is_skipped_and_counted(
    env: SimpleNamespace,
) -> None:
    from openexecutive.people import store as people_store

    _person("Pat Principal", principal=True)
    # Staff kept by the reset hold addresses on these two domains.
    people_store.upsert_person(full_name="Sam Staff", email="sam@harborelectric.example", kind="team")
    people_store.upsert_person(full_name="Ola Ops", email="ola@ops.example", kind="team")
    rows = {"correspondents": [
        *EXAMPLE["correspondents.yaml"]["correspondents"],
        {"full_name": "Una Under", "email": "una@mail.ops.example", "last_met_at": "2026-11-20"},
        {"full_name": "Ned Near", "email": "ned@notops.example", "last_met_at": "2026-11-20"},
    ]}
    summary = await dr.demo_reset(_v2(env.tmp, rows), env.settings)
    # Marcus (the same domain as Sam) and Una (under ops.example) are skipped;
    # Ned's domain only ends in the same letters, so he loads.
    assert (summary["correspondents_seeded"], summary["correspondents_skipped"]) == (2, 2)
    assert [email for _, email in _contacts(env.db)] == [
        "lorraine.castillo@metrotransit.example", "ned@notops.example",
    ]
