"""The stalled-approvals job: the approvals waiting in ERPNext's workflows
that have stalled, told to the principal and, once listed for readers, to
each document's own people, each in a notice of their own.

At 09:00 and 14:00 company time, Monday to Friday, and when ERPNext says a
document's workflow moved (``wakes``, below), it makes one read: the
job-only tool ``approvals_waiting`` (gateway ``erpnext__approvals_waiting``,
withheld from every turn and opened to this job alone,
``connected_systems.JOB_WITHHELD_EXCEPTIONS``). Code builds its two
arguments: the company from the job's settings and ``limit`` fixed at
``READ_LIMIT``. oe_connector answers, for each open Workflow Action on one
of ``DOCTYPES``, the document's figures and, by email, its requester, its
assignees who may act ("assigned", with the one allowed role they hold) and
the others who may act ("may_act", likewise), at most ``PEOPLE_MAX``. The
answer's shape is held to the shared contract (``check_result``,
``tests/fixtures/erpnext/approvals_waiting_vector.json``): anything else is
a failed read, and so is any refusal (``REFUSALS`` names the contract's
own, each with its code).

Its rules are code (``build``), tested on fixed data:

- **Who is unavailable** comes from People alone, for team members matched
  by their address or an alias (``unavailable``): on leave through today,
  or with availability windows none of which is open for the rest of
  today's working hours (``top_three.working_hours``, in the company's time
  zone). Contacts, demo people and addresses that match nobody count as
  available and are never named; what can't be known counts as available.
- **It waits on** its assignees who may act, else everyone who may act.
- **Its clock** counts working days (Monday to Friday) from the later of the
  action's opening and the newest assignment.
- **Stalled** when everyone it waits on is unavailable (at once: waiting
  won't help), or when the clock reaches ``wait_days``.

What it leaves: **one notice, the principal's, "Stalled approvals"**, kept
current (``updates_notice``), with up to ``NOTICE_MAX`` rows, then a count:
each the document, its amount and currency, the party and the state
(ERPNext's text, capped here and cleaned and wrapped by the runner), the
stage, and the team members it waits on and the others who may act, each
with their role. No row says why someone is unavailable or until when.

**Each document's own people** (``reader_rows``), from the same run's read,
each a line in their own notice, only team members who are available, never
the principal (whose notice is whole), a contact, a demo person or anyone
off the team:

- *cover readers*, the others who may act, at most ``COVER_MAX`` a document,
  ordered as ``people.store.find_approvers`` orders people: "Assigned to
  Morgan Hale, who is unavailable. You may act on it." when everyone it
  waits on is away, else "Waiting 3 working days. You may act on it too.";
- *the people it waits on*, at the too-long stage only: "Waiting 3 working
  days for you.";
- *the requester*: "Morgan Hale, to whom it's assigned, is unavailable. Ellen
  Brooks may act on it too." or "Waiting 3 working days. Ellen Brooks may
  act on it too.", and "Nobody else on the team who may act on it is
  available." when nobody else may act or all are away.

A cover reader's and a reminded person's rows make their "Approvals you may
act on"; a requester's, their "Your requests waiting". Each row shows the
document, its amount in the company's currency, the party and the state,
never why or until when, and never a role. At most ``NOTICE_MAX`` rows a
notice, then a count. These go out only with both apps' word: the read's
own ``readers`` is "approvers" (the site lists the job for them) and this
install lists the job (``ERPNEXT_NAMED_KINDS``, ``watch.cards.readers_on``),
through the runner's
readers' notices (``CardSpec.reader``): private to each reader, in their
"Needs you", with the title alone in their own chat. oe_connector named
each person as one who may read and act on the document, checked as them,
so no reader is checked again. A row its reader dismissed
(``watch.dismissals``, by the digest of its Workflow Action's name) is left
out of their notice, and a notice with none left isn't left; a row of a
notice a run closed so may still be reopened for two of the job's working
days. Dismissals that can't be read hold every reader's notice as it is that
run (``registry.READERS_HELD``), unless nothing is stalled.

No card, no model, no reason step: every line is code's. A run that would
leave more than ``BREAKER`` people a notice leaves only the principal's,
with a note, and its audit row says so (``audit`` counts only).
"""
from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from openexecutive.watch.dismissals import row_digest
from openexecutive.watch.registry import (
    READERS_HELD,
    CardSpec,
    DraftSpec,
    Prior,
    ReadArguments,
    Settings,
    WatchJob,
    WatchRead,
)

if TYPE_CHECKING:
    from openexecutive.people.models import Person

logger = logging.getLogger(__name__)

JOB_ID = "stalled-approvals"
TOOL = "approvals_waiting"
# The read's entry in oe_connector_watch_jobs: its two arguments, nothing else.
SHAPE: Mapping[str, Any] = {"company": "$company", "limit": "$int"}
# The contract's own bounds (the shared vector pins them).
READ_LIMIT = 50
PEOPLE_MAX = 10
COMPANY_MAX = 140
# The DocTypes whose approvals it watches, as the contract lists them.
DOCTYPES: tuple[str, ...] = (
    "Purchase Order", "Purchase Invoice", "Purchase Receipt", "Sales Order", "Sales Invoice", "Quotation",
    "Delivery Note", "Material Request", "Dunning",
)
PARTS: tuple[str, ...] = ("requester", "assigned", "may_act")
WORKFLOW_ACTION = "Workflow Action"
# oe_connector's refusals of the read, word for word, each with the run's
# reason code (runner.REASONS). Any other text is a failed read too.
REFUSALS: Mapping[str, str] = {
    "approvals_waiting reads who may act, so it needs role reads on this site (oe_connector_role_reads).":
        "approvals_role_reads_off",
    "approvals_waiting is the stalled-approvals job's own read; it runs for no other caller.":
        "approvals_not_the_job",
    "approvals_waiting: no company of that name on this site.": "approvals_unknown_company",
}
NOTICE_MAX = 10
# More people than this would be told once each document's own people are:
# the run leaves the principal's notice only, and says so.
BREAKER = 25
# Names and roles a row shows of one list, then a count.
NAMES_SHOWN = 4
NAME_MAX = 60
# Every ERPNext text is capped at this before it is cleaned.
TEXT_MAX = 140
# A notice value: the row's people lists, at most NAMES_SHOWN names and roles.
VALUE_CHARS = 400
WAIT_DAYS = 3
TITLE = "Stalled approvals"
SUBJECT = "Stalled approvals: {n}"
SUBJECT_NONE = "Stalled approvals: none now"
# A reader's two notices: theirs to act on, and their own requests.
ACT_TITLE = "Approvals you may act on"
ASKED_TITLE = "Your requests waiting"
SUBJECTS = r"Stalled approvals: (?:\d{1,3}|none now)|Approvals you may act on|Your requests waiting"
# Who besides the principal its notices reach: each document's own people.
READERS = "approvers"
# The read's own word that the site lists the job for them (its ``readers``).
SITE_READERS = "approvers"
# Cover readers a document, at most.
COVER_MAX = 3
# New notices a day across its runs: the principal's, and two a reader.
CARD_CAP_DAY = 50
READER_MORE_LINE = "and {n} more, not shown here."
NOBODY_SENTENCE = "Nobody else on the team who may act on it is available."
# Told once to the others on an approval someone took on themselves.
TOOK_IT = "{name} took it."
# On the principal's notice while readers' notices are held.
PAUSED_LINE = "Nobody else was told about these approvals this time: the rows people had dismissed couldn't be read."
MORE_LINE = "and {n} more stalled approvals, not shown here."
CUT_LINE = "The ERP listed only the first 50 approvals waiting, so more may have stalled."
BREAKER_LINE = (
    "More than 25 people would be told of these approvals, so only this notice was left: nobody else was told."
)
NONE_LINE = "No approval waiting in the ERP has stalled now."
NOBODY_ELSE = "nobody else on the team who may act on it is available"
NOBODY_NAMED = "nobody who may act on it could be named"
_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# A role as ERPNext names one: words only, never a separator the notice uses
# (a comma or a semicolon), so a role can't pass for code's "unavailable" or
# add a name of its own.
_ROLE = re.compile(r"[\w &/.\-]{1,140}")
_CURRENCY = re.compile(r"[A-Z]{3}")


# --------------------------------------------------------------------------- #
# The read
# --------------------------------------------------------------------------- #


def _arguments(settings: Settings, today: date, prior: Prior = ()) -> ReadArguments:
    """The read's arguments, built in code: the job's company and the fixed
    limit. An unset company fails the run's build (the setting is required)."""
    company = settings.get("company")
    if not isinstance(company, str) or not company or len(company) > COMPANY_MAX:
        raise ValueError("the job's company isn't set")
    return {"company": company, "limit": READ_LIMIT}


def _stamp(value: object) -> datetime | None:
    if not isinstance(value, str) or _STAMP_RE.fullmatch(value) is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007 - the site's own clock, as written
    except ValueError:
        return None


def _text(value: object, *, empty: bool = False) -> bool:
    return isinstance(value, str) and (empty or bool(value.strip())) and len(value) <= TEXT_MAX


def _email(value: object) -> bool:
    return isinstance(value, str) and 3 <= len(value) <= 320 and "@" in value and value == value.strip()


def _person_ok(person: object) -> bool:
    if not isinstance(person, Mapping) or person.get("part") not in PARTS or not _email(person.get("email")):
        return False
    if person["part"] == "requester":
        return set(person) == {"email", "part"}
    role = person.get("role")
    # Checked as it will be shown: NFKC-folded text equal to itself, so no
    # character turns into a separator after the check.
    return (
        set(person) == {"email", "part", "role"} and isinstance(role, str) and bool(role.strip())
        and unicodedata.normalize("NFKC", role) == role and bool(_ROLE.fullmatch(role))
    )


def _item_ok(item: object) -> bool:
    keys = {
        "doctype", "name", "currency", "amount", "party", "state", "action", "opened", "assigned_since", "people",
    }
    if not isinstance(item, Mapping) or set(item) != keys:
        return False
    amount = item["amount"]
    if (
        item["doctype"] not in DOCTYPES or not _text(item["name"])
        or not isinstance(item["currency"], str) or not _CURRENCY.fullmatch(item["currency"])
        or not (amount is None or (
            not isinstance(amount, bool) and isinstance(amount, int | float) and math.isfinite(amount)
        ))
        # None when there's none, never "" (the contract).
        or not (item["party"] is None or _text(item["party"])) or not _text(item["state"])
        or not _text(item["action"]) or _stamp(item["opened"]) is None
        or not (item["assigned_since"] is None or _stamp(item["assigned_since"]) is not None)
    ):
        return False
    people = item["people"]
    if not isinstance(people, list) or len(people) > PEOPLE_MAX or not all(_person_ok(p) for p in people):
        return False
    requesters = [p["email"].lower() for p in people if p["part"] == "requester"]
    others = {p["email"].lower() for p in people if p["part"] != "requester"}
    # The requester at most once, and never also one who may act.
    return len(requesters) <= 1 and not set(requesters) & others


def check_result(arguments: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """Whether ``result`` is exactly the contract's shape for a call with
    ``arguments``: its company, ``truncated`` and at most ``limit`` waiting
    approvals, each with exactly its fields, of the listed DocTypes, with at
    most ``PEOPLE_MAX`` people, a role on each one who may act and none on
    the requester, and ``readers``: "approvers" when the site lists the job
    for approvers, else None. Anything else is a failed read."""
    if not isinstance(result, Mapping) or set(result) != {"company", "truncated", "waiting", "readers"}:
        return False
    if result["readers"] is not None and result["readers"] != SITE_READERS:
        return False
    waiting = result["waiting"]
    limit = arguments.get("limit")
    return (
        result["company"] == arguments.get("company")
        and isinstance(result["truncated"], bool)
        and isinstance(waiting, list)
        and isinstance(limit, int) and len(waiting) <= limit
        and all(_item_ok(item) for item in waiting)
    )


# --------------------------------------------------------------------------- #
# What waits
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Someone:
    email: str
    part: str
    role: str


@dataclass(frozen=True)
class Waiting:
    doctype: str
    name: str
    currency: str
    # None where the DocType has none (a Material Request).
    amount: float | None
    party: str
    state: str
    action: str
    since: date
    people: tuple[Someone, ...]

    def part(self, part: str) -> list[Someone]:
        return [p for p in self.people if p.part == part]


def _capped(value: object) -> str:
    """ERPNext's text capped before anything cleans it: one line, at most
    ``TEXT_MAX``."""
    if not isinstance(value, str):
        return ""
    return " ".join(_CONTROL.sub(" ", value[:TEXT_MAX]).split())


def waiting(result: Mapping[str, Any]) -> list[Waiting]:
    """The read's approvals waiting (already held to the contract by
    ``check_result``; raises on anything else)."""
    out: list[Waiting] = []
    for item in result["waiting"]:
        opened = _stamp(item["opened"])
        assigned = _stamp(item["assigned_since"])
        if opened is None:
            raise ValueError("an approval with no opening")
        since = max(opened, assigned) if assigned is not None else opened
        out.append(Waiting(
            doctype=item["doctype"], name=_capped(item["name"]), currency=_capped(item["currency"]),
            amount=None if item["amount"] is None else float(item["amount"]),
            party=_capped(item["party"]), state=_capped(item["state"]),
            action=str(item["action"]), since=since.date(),
            people=tuple(
                Someone(email=str(p["email"]).strip().lower(), part=p["part"], role=_capped(p.get("role")))
                for p in item["people"]
            ),
        ))
    return out


def working_days(start: date, end: date) -> int:
    """The working days (Monday to Friday) after ``start`` up to and with
    ``end``: an approval opened on a Wednesday has waited 5 by the next."""
    if end <= start:
        return 0
    weeks, rest = divmod((end - start).days, 7)
    tail = sum(1 for n in range(1, rest + 1) if (start + timedelta(days=weeks * 7 + n)).weekday() < 5)
    return weeks * 5 + tail


# --------------------------------------------------------------------------- #
# Who is unavailable
# --------------------------------------------------------------------------- #


def team_by_address(people: Sequence[Person]) -> dict[str, Person]:
    """Each active team member's address and aliases, normalised, to them.
    Contacts and demo people are left out, so they are never matched, named
    or judged unavailable; an address two people share matches nobody."""
    from openexecutive.people.identity import addresses_of, normalize_address

    out: dict[str, Person] = {}
    shared: set[str] = set()
    for person in people:
        if person.kind != "team" or person.demo or not person.active or person.id is None:
            continue
        for address in addresses_of(person):
            norm = normalize_address(address)
            if norm in out and out[norm].id != person.id:
                shared.add(norm)
            out.setdefault(norm, person)
    for norm in shared:
        out.pop(norm, None)
    return out


def unavailable(person: Person, *, today: date, now: datetime, zone: tzinfo, hours: tuple[time, time]) -> bool:
    """Whether People say ``person`` is away for the rest of today's working
    hours: on leave through today or later, or with availability windows none
    of which is open from now (or the start of the working day) until its
    end (``channel.next_window_for``). Past today's working hours nothing is
    judged by windows. Unknown is available."""
    from openexecutive.people.channel import is_within_availability, next_window_for

    if person.on_leave_until is not None and person.on_leave_until >= today:
        return True
    if not person.availability:
        return False
    start = datetime.combine(today, hours[0], tzinfo=zone)
    end = datetime.combine(today, hours[1], tzinfo=zone)
    at = max(now, start)
    if at >= end:
        return False
    # Leave was judged above, on the company's day: windows only here.
    windows = person.model_copy(update={"on_leave_until": None})
    if is_within_availability(windows, now=at):
        return False
    opens = next_window_for(windows, after=at)
    return opens is None or opens >= end


# --------------------------------------------------------------------------- #
# The notice
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Stalled:
    item: Waiting
    days: int
    # Everyone it waits on is unavailable (the stage "away"), else "waiting".
    away: bool
    waits_on: tuple[Someone, ...]
    others: tuple[Someone, ...]


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _money(amount: float | None, currency: str) -> str:
    if amount is None:
        return "none on this document"
    return f"{amount:,.2f}{f' {currency}' if currency else ''}"


def _who(someone: Someone, team: Mapping[str, Person], away: set[str]) -> str:
    person = team[someone.email]
    name = " ".join(person.full_name.split())[:NAME_MAX] or "a team member"
    # The role in its own labelled slot: ERPNext's words never stand where
    # code's "unavailable" does.
    role = f"role {someone.role[:NAME_MAX]}" if someone.role else ""
    marks = ", ".join(m for m in (role, "unavailable" if someone.email in away else "") if m)
    # No parentheses: the notice's cleaning drops them.
    return f"{name}, {marks}" if marks else name


def _people_text(found: Sequence[Someone], team: Mapping[str, Person], away: set[str]) -> str:
    """Team members by name, each with their role (and "unavailable"), at
    most ``NAMES_SHOWN``, one after another with semicolons; everyone else
    counted, never named."""
    named = [s for s in found if s.email in team]
    shown = [_who(s, team, away) for s in named[:NAMES_SHOWN]]
    more = len(named) - len(shown)
    if more:
        shown.append(f"{more} more on the team")
    outside = len(found) - len(named)
    if outside:
        shown.append(_plural(outside, "other", "others"))
    return "; ".join(shown)


def _names(found: Sequence[Someone], team: Mapping[str, Person]) -> str:
    named = [" ".join(team[s.email].full_name.split())[:NAME_MAX] or "a team member" for s in found]
    shown = named[:NAMES_SHOWN]
    if len(named) > NAMES_SHOWN:
        shown.append(f"{len(named) - NAMES_SHOWN} more")
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _stage(found: Stalled, team: Mapping[str, Person]) -> str:
    """Where it stands, in code's words: never why, never until when."""
    if found.away:
        if not found.waits_on:
            return NOBODY_NAMED
        verb = "is" if len(found.waits_on) == 1 else "are"
        if found.waits_on[0].part == "assigned":
            return f"assigned to {_names(found.waits_on, team)}, who {verb} unavailable"
        return f"{_names(found.waits_on, team)}, who may act, {verb} unavailable"
    return f"waiting {_plural(found.days, 'working day', 'working days')}"


def _row(found: Stalled, team: Mapping[str, Person], away: set[str]) -> CardSpec:
    item = found.item
    values: list[tuple[str, str]] = [
        ("Amount", _money(item.amount, item.currency)),
        ("Party", item.party or "none named"),
        ("State", item.state),
        ("Stage", _stage(found, team)),
        ("Waiting", _plural(found.days, "working day", "working days")),
    ]
    if found.waits_on:
        values.append(("Waits on", _people_text(found.waits_on, team, away)))
    others = _people_text(found.others, team, away)
    if not any(s.email in team and s.email not in away for s in found.others):
        others = f"{others}; {NOBODY_ELSE}" if others else NOBODY_ELSE
    values.append(("Others who may act", others))
    return CardSpec(key=f"approval:{item.action}", summary=f"{item.doctype} {item.name}", values=tuple(values))


def stalled(
    items: Sequence[Waiting], settings: Settings, today: date, team: Mapping[str, Person], away: set[str],
) -> list[Stalled]:
    """The approvals that have stalled, the away ones first, then the longest
    waiting, the largest, and by DocType and name."""
    wait_days = int(settings["wait_days"])
    out: list[Stalled] = []
    for item in items:
        assigned = item.part("assigned")
        waits_on = tuple(assigned or item.part("may_act"))
        others = tuple(item.part("may_act")) if assigned else ()
        days = working_days(item.since, today)
        # Only a team member can be known to be away; anyone else counts as there.
        everyone_away = all(s.email in team and s.email in away for s in waits_on)
        if everyone_away or days >= wait_days:
            out.append(Stalled(item, days, everyone_away, waits_on, others))
    return sorted(out, key=lambda s: (not s.away, -s.days, -(s.item.amount or 0.0), s.item.doctype, s.item.name))


# --------------------------------------------------------------------------- #
# Each document's own people
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ReaderRow:
    """One line in one reader's notice: ``notice`` "act" (theirs to act on)
    or "asked" (their own request). ``cover``: a cover reader's row, which
    they may take on themselves ("I'll take it"). ``order``: where a
    requester's row sorts in their notice (``asked_order``), by People's
    view alone, so its place never says what their calendar did."""

    reader: int
    notice: str
    found: Stalled
    line: str
    cover: bool = False
    order: tuple[Any, ...] = ()


def asked_order(f: Stalled, away_by_people: bool) -> tuple[Any, ...]:
    """A requester's row's place: those away by People's leave and hours
    first, then the longest waiting, the largest, by DocType and name."""
    return (not away_by_people, -f.days, -(f.item.amount or 0.0), f.item.doctype, f.item.name)


def _name(person: Person) -> str:
    return " ".join(person.full_name.split())[:NAME_MAX] or "a team member"


def _joined(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _available(found: Sequence[Someone], team: Mapping[str, Person], away: set[str]) -> list[Person]:
    """The available team members among ``found``, once each, as
    ``people.store.find_approvers`` orders people: the principal last, then
    the fastest response time, then the oldest row."""
    people: dict[int, Person] = {}
    for someone in found:
        person = team.get(someone.email)
        if person is not None and person.id is not None and someone.email not in away:
            people.setdefault(person.id, person)
    return sorted(people.values(), key=lambda p: (p.is_principal, p.response_sla_hours, p.id or 0))


def reader_rows(
    found: Sequence[Stalled], team: Mapping[str, Person], away: set[str], *,
    people_away: set[str] | None = None, wait_days: int | None = None,
) -> list[ReaderRow]:
    """Each document's own people's lines, in the order of ``found``: its
    cover readers, the people it waits on (too long only) and its requester,
    available team members only and never the principal. Never a role, a
    reason or a date. The requester's line counts someone unavailable only
    by People's leave and hours (``people_away``), never by their calendar
    alone, and is left only when that view has stalled it too (everyone it
    waits on away by People, or ``wait_days`` reached)."""
    out: list[ReaderRow] = []
    for f in found:
        days = _plural(f.days, "working day", "working days")
        # Who else may act and is there, the principal among them (named,
        # never told: their notice is whole).
        covers = _available(f.others, team, away)[:COVER_MAX]
        verb = "is" if len(f.waits_on) == 1 else "are"
        for person in covers:
            if person.is_principal or person.id is None:
                continue
            if not f.away:
                line = f"Waiting {days}. You may act on it too."
            elif f.waits_on and f.waits_on[0].part == "assigned":
                line = f"Assigned to {_names(f.waits_on, team)}, who {verb} unavailable. You may act on it."
            else:
                line = f"{_names(f.waits_on, team)}, who may act, {verb} unavailable. You may act on it."
            out.append(ReaderRow(person.id, "act", f, line, cover=True))
        if not f.away:
            for person in _available(f.waits_on, team, away):
                if not person.is_principal and person.id is not None:
                    out.append(ReaderRow(person.id, "act", f, f"Waiting {days} for you."))
        # The requester's view: People's leave and hours only.
        seen = away if people_away is None else people_away
        by_people = all(s.email in team and s.email in seen for s in f.waits_on)
        if not by_people and wait_days is not None and f.days < wait_days:
            continue
        asked_covers = _available(f.others, team, seen)[:COVER_MAX]
        for person in _available(f.item.part("requester"), team, seen):
            if person.is_principal or person.id is None:
                continue
            tail = (
                f"{_joined([_name(p) for p in asked_covers])} may act on it too." if asked_covers else NOBODY_SENTENCE
            )
            if not by_people:
                line = f"Waiting {days}. {tail}"
            elif not f.waits_on:
                line = NOBODY_SENTENCE
            elif f.waits_on[0].part == "assigned":
                line = f"{_names(f.waits_on, team)}, to whom it's assigned, {verb} unavailable. {tail}"
            else:
                line = f"{_names(f.waits_on, team)}, who may act on it, {verb} unavailable. {tail}"
            out.append(ReaderRow(person.id, "asked", f, line, order=asked_order(f, by_people)))
    return out


def readers(rows: Sequence[ReaderRow]) -> int:
    """How many people these rows would leave a notice: the breaker's count."""
    return len({row.reader for row in rows})


def _reader_item(row: ReaderRow) -> CardSpec:
    item = row.found.item
    return CardSpec(
        key=f"approval:{row_digest(item.action)}",
        summary=f"{item.doctype} {item.name}",
        values=(
            ("Amount", _money(item.amount, item.currency)),
            ("Party", item.party or "none named"),
            ("State", item.state),
            ("Stalled", row.line),
        ),
    )


def reader_notices(
    rows: Sequence[ReaderRow], settings: Settings, dismissed: Mapping[int, frozenset[str]],
) -> tuple[list[CardSpec], int]:
    """Each reader's notices from ``rows``, less the rows they dismissed
    (``dismissed``: their People id to row digests), none with no row left;
    and how many rows were left out so."""
    grouped: dict[tuple[int, str], list[ReaderRow]] = {}
    for row in rows:
        grouped.setdefault((row.reader, row.notice), []).append(row)
    out: list[CardSpec] = []
    left_out = 0
    for (reader, notice), mine in sorted(grouped.items()):
        if notice == "asked":
            # A requester's own order, by People's view only.
            mine = sorted(mine, key=lambda r: r.order)
        marks = dismissed.get(reader, frozenset())
        kept = [r for r in mine if row_digest(r.found.item.action) not in marks]
        left_out += len(mine) - len(kept)
        if not kept:
            continue
        title = ACT_TITLE if notice == "act" else ASKED_TITLE
        more = len(kept) - NOTICE_MAX
        out.append(CardSpec(
            key=f"{notice_key(settings)}:{notice}:{reader}",
            summary=title,
            items=tuple(_reader_item(r) for r in kept[:NOTICE_MAX]),
            notes=(READER_MORE_LINE.format(n=more),) if more > 0 else (),
            count=len(kept),
            subject=title,
            reader=reader,
            # Every row of theirs, dismissed ones too: the rows they may
            # dismiss or reopen on it, the shown ones first, in their order.
            rows=tuple(
                (row_digest(r.found.item.action), _reader_item(r).summary, n < min(len(kept), NOTICE_MAX))
                for n, r in enumerate([*kept, *(r for r in mine if r not in kept)])
            ),
            # Their cover rows, dismissed ones too: the ones they may take
            # on themselves ("I'll take it").
            covers=tuple(
                (row_digest(r.found.item.action), r.found.item.action, r.found.item.doctype, r.found.item.name)
                for r in mine if r.cover
            ),
        ))
    return out, left_out


def took_rows(
    took: Sequence[tuple[int, str, str, str]], items: Sequence[Waiting], found: Sequence[Stalled], today: date,
    team: Mapping[str, Person],
) -> list[ReaderRow]:
    """The "<name> took it." lines for the others on an approval someone
    took on themselves (``took``: each reader, their notice, the row and the
    taker's name), for an approval still waiting that has no stalled row this
    run (a stalled one's own rows say where it stands now), only to a reader
    this run's read still names on that approval (by their address). Never
    to the taker."""
    stalled_rows = {row_digest(f.item.action) for f in found}
    by_row = {row_digest(item.action): item for item in items}
    out: list[ReaderRow] = []
    for reader, notice, row, taker in took:
        item = by_row.get(row)
        if item is None or row in stalled_rows or notice not in ("act", "asked"):
            continue
        on_it = {team[s.email].id for s in item.people if s.email in team}
        if reader not in on_it:
            continue
        days = working_days(item.since, today)
        name = " ".join(taker.split())[:NAME_MAX] or "Someone on the team"
        took_it = Stalled(item, days, False, (), ())
        out.append(ReaderRow(reader, notice, took_it, TOOK_IT.format(name=name), order=asked_order(took_it, False)))
    return out


def notice_key(settings: Settings) -> str:
    return f"stalled:{settings['company']}"


def build(
    reads: Sequence[Mapping[str, Any]], settings: Settings, today: date, *, roster: Sequence[Person] = (),
    now: datetime | None = None, zone: tzinfo = UTC, hours: tuple[time, time] = (time(9), time(18)),
    still_open: bool = False, readers_on: bool = False, dismissed: Mapping[int, frozenset[str]] | None = None,
    readers_held: bool = False, calendar_away: frozenset[int] = frozenset(),
    took: Sequence[tuple[int, str, str, str]] = (),
) -> list[CardSpec | DraftSpec]:
    """The principal's "Stalled approvals" notice from the read and People
    (``roster``: the active team). ``still_open``: whether last run's notice
    is still open, so a run with nothing stalled rewrites it to say so
    rather than leave it standing. With ``readers_on`` (this install's
    switch) and the read's own ``readers`` "approvers" (the site's), and the
    breaker not tripped, each reader's own notices too (``reader_notices``),
    less the rows they ``dismissed``. ``readers_held``: their dismissals
    couldn't be read, so none is built and the runner leaves their notices
    as they are (``registry.READERS_HELD``). ``calendar_away``: the People
    ids their own calendar says are out for the rest of today's working
    hours (``delegation.calendar_away``). ``took``: the others to tell that
    someone took an approval on themselves (``took_rows``)."""
    [result] = reads
    readers_on = readers_on and result.get("readers") == SITE_READERS and not readers_held
    items = waiting(result)
    team = team_by_address(roster)
    at = now if now is not None else datetime.combine(today, hours[0], tzinfo=zone)
    involved = {s.email for item in items for s in item.people if s.email in team}
    # People's leave and hours; and, for the principal's notice and those
    # who may act, a person's own calendar too, as their switch says.
    people_away = {e for e in involved if unavailable(team[e], today=today, now=at, zone=zone, hours=hours)}
    away = people_away | {e for e in involved if team[e].id in calendar_away}
    found = stalled(items, settings, today, team, away)
    counts = {
        "waiting": len(items),
        "stalled": len(found),
        "stalled_unavailable": sum(1 for f in found if f.away),
        "stalled_waiting": sum(1 for f in found if not f.away),
        "truncated": int(result.get("truncated") is True),
    }
    took_now = took_rows(took, items, found, today, team) if readers_on else []
    if not found and not took_now:
        # Nothing stalled: nobody has a row, so their notices close whatever
        # their dismissals say; nothing is held.
        if not still_open:
            return []
        return [CardSpec(
            key=notice_key(settings), summary=TITLE, notes=(NONE_LINE,), subject=SUBJECT_NONE,
            to_principal=True,
            audit={**counts, "readers": 0, "breaker": 0, "reader_notices": 0, "rows_dismissed": 0, READERS_HELD: 0},
        )]
    if not found:
        # Only someone's take to tell the others: their notices, and the
        # principal's says nothing has stalled.
        theirs, _ = reader_notices(took_now, settings, dismissed or {})
        principal = [CardSpec(
            key=notice_key(settings), summary=TITLE, notes=(NONE_LINE,), subject=SUBJECT_NONE,
            to_principal=True,
            audit={
                **counts, "readers": 0, "breaker": 0, "reader_notices": len(theirs), "rows_dismissed": 0,
                READERS_HELD: 0, "took_told": len(took_now),
            },
        )] if still_open or theirs else []
        return [*principal, *theirs]
    held = {READERS_HELD: int(readers_held)}
    rows = [
        *reader_rows(found, team, away, people_away=people_away, wait_days=int(settings["wait_days"])), *took_now,
    ]
    told = readers(rows)
    tripped = told > BREAKER
    theirs, left_out = (
        reader_notices(rows, settings, dismissed or {}) if readers_on and not tripped else ([], 0)
    )
    notes: list[str] = []
    if len(found) > NOTICE_MAX:
        notes.append(MORE_LINE.format(n=len(found) - NOTICE_MAX))
    if result.get("truncated") is True:
        notes.append(CUT_LINE)
    if tripped:
        notes.append(BREAKER_LINE)
    if readers_held:
        notes.append(PAUSED_LINE)
    return [CardSpec(
        key=notice_key(settings),
        summary=TITLE,
        items=tuple(_row(f, team, away) for f in found[:NOTICE_MAX]),
        notes=tuple(notes),
        count=len(found),
        subject=SUBJECT.format(n=min(len(found), 999)),
        to_principal=True,
        audit={
            **counts, "shown": min(len(found), NOTICE_MAX), "readers": told, "breaker": int(tripped),
            "reader_notices": len(theirs), "rows_dismissed": left_out, **held, "took_told": len(took_now),
            # Readers on, but past the breaker: their open notices close.
            "breaker_closes_readers": int(tripped and readers_on),
        },
    ), *theirs]


def _now() -> datetime:
    return datetime.now(UTC)


def _build(reads: Sequence[Mapping[str, Any]], settings: Settings, today: date) -> list[CardSpec | DraftSpec]:
    """``build`` with this install's People, the time now, the company's time
    zone and working hours, whether last run's notice is still open, whether
    its readers are on and the rows they dismissed. Marks on rows no longer
    waiting (from a read that wasn't cut short) or past their days go first.
    Marks that can't be read leave no reader a notice this run."""
    from openexecutive.briefing.top_three import working_hours
    from openexecutive.memory.workspace_settings import get_user_timezone
    from openexecutive.people.store import list_people
    from openexecutive.watch import dismissals
    from openexecutive.watch.cards import readers_on
    from openexecutive.watch.runner import _still_open, dedup_key

    now = _now()
    [result] = reads
    try:
        still = None if result.get("truncated") is True else {
            row_digest(str(item["action"])) for item in result["waiting"]
        }
        dismissals.prune(JOB_ID, still, now=now)
    except Exception:
        logger.warning("watch: job %s couldn't forget its readers' old dismissals this run", JOB_ID)
    # Both apps' word: this install's switch and the site's (the read's readers).
    on = readers_on(JOB) and result.get("readers") == SITE_READERS
    marks: dict[int, frozenset[str]] = {}
    held = False
    if on:
        try:
            marks = dismissals.dismissed(JOB_ID)
        except Exception:
            # Readers' notices stay exactly as they are: none written or closed.
            logger.warning("watch: job %s couldn't read its readers' dismissals; their notices are held", JOB_ID)
            on, held = False, True
    roster = list_people()
    zone = get_user_timezone()
    team = team_by_address(roster)
    away = _calendar_away(team, (now.astimezone(zone)).date())
    took, taken = _took(settings, team) if on else ([], [])
    out = build(
        reads, settings, today, roster=roster, now=now, zone=zone, hours=working_hours(),
        still_open=_still_open(dedup_key(JOB_ID, notice_key(settings))), readers_on=on, dismissed=marks,
        readers_held=held, calendar_away=away, took=took,
    )
    if taken:
        from openexecutive.watch import takes

        try:
            takes.mark_told(JOB_ID, taken)
        except Exception:
            logger.warning("watch: job %s couldn't record that its takes were told", JOB_ID)
    counts = next((dict(s.audit) for s in out if isinstance(s, CardSpec) and s.audit), {})
    # Counts only: never a name, an address or a document.
    logger.info(
        "watch: job %s found %d stalled of %d waiting", JOB_ID, counts.get("stalled", 0), counts.get("waiting", 0),
    )
    return out


def _calendar_away(team: Mapping[str, Person], today: date) -> frozenset[int]:
    """The team members' People ids their own calendar says are out now, as
    the run's prefetch kept it (``delegation.calendar_away``); none on an
    install that doesn't offer it. Never raises."""
    from openexecutive.delegation import calendar_away

    try:
        if not calendar_away.offered():
            return frozenset()
        people = {p.id: p for p in team.values() if p.id is not None}
        return frozenset(calendar_away.away_now(people.values(), today))
    except Exception:
        logger.warning("watch: job %s couldn't read its calendar answers; none counted", JOB_ID)
        return frozenset()


def _took(
    settings: Settings, team: Mapping[str, Person],
) -> tuple[list[tuple[int, str, str, str]], list[tuple[str, int]]]:
    """Who to tell that someone took an approval on themselves: each
    (reader, their notice, row, taker's name), for the others whose notice
    last listed that row; and the takes this covers (told this run, or with
    nobody to tell). Never raises."""
    from openexecutive.watch import takes
    from openexecutive.watch.runner import _still_open, dedup_key
    from openexecutive.watch.settings import readers_with_row

    try:
        taken = takes.untold(JOB_ID)
        if not taken:
            return [], []
        from openexecutive.people.store import get_person

        people = {p.id: p for p in team.values() if p.id is not None and not p.is_principal}
        keys = {
            dedup_key(JOB_ID, f"{notice_key(settings)}:{notice}:{pid}"): (pid, notice)
            for pid in people for notice in ("act", "asked")
        }
        # Only a notice still open: one this run rewrites, never a new one.
        open_keys = {k: v for k, v in keys.items() if _still_open(k)}
        out: list[tuple[int, str, str, str]] = []
        for row, taker_id in taken:
            taker = get_person(taker_id)
            name = _name(taker) if taker is not None else ""
            for pid, notice in readers_with_row(open_keys, row):
                if pid != taker_id:
                    out.append((pid, notice, row, name))
        return out, taken
    except Exception:
        logger.warning("watch: job %s couldn't read who took an approval; nothing told this run", JOB_ID)
        return [], []


async def _prefetch(reads: Sequence[Mapping[str, Any]], settings: Settings, today: date) -> None:
    """Before the rules: read, through their own mailbox client, the
    calendars of the team members on these approvals who turned on "Tell
    approvers when my calendar says I'm out" and whom People don't already
    count away, at most ``calendar_away.READS_PER_RUN``, each answer kept an
    hour (``delegation.calendar_away.refresh``). Nothing on an install that
    doesn't offer it."""
    from openexecutive.briefing.top_three import working_hours
    from openexecutive.delegation import calendar_away
    from openexecutive.memory.workspace_settings import get_user_timezone
    from openexecutive.people.store import list_people

    if not calendar_away.offered():
        return
    [result] = reads
    items = waiting(result)
    team = team_by_address(list_people())
    now, zone, hours = _now(), get_user_timezone(), working_hours()
    local = now.astimezone(zone)
    people: dict[int, Person] = {}
    for item in items:
        for someone in item.people:
            person = team.get(someone.email)
            if (
                person is not None and person.id is not None and person.id not in people
                and not unavailable(person, today=local.date(), now=local, zone=zone, hours=hours)
            ):
                people[person.id] = person
    await calendar_away.refresh(people.values(), now=now, zone=zone, hours=hours)


# What wakes it, declared beside its read (which names no DocType): an
# approval opening (a Workflow Action's insert), and a document's workflow
# state moving (no state name: names are free text) or its cancelling.
WAKES: frozenset[tuple[str, str]] = frozenset(
    {(WORKFLOW_ACTION, "insert")} | {(d, "workflow") for d in DOCTYPES} | {(d, "cancel") for d in DOCTYPES}
)


JOB: WatchJob = WatchJob(
    id=JOB_ID,
    title=TITLE,
    wakes=WAKES,
    reads=(WatchRead(TOOL, SHAPE, _arguments, "the approvals waiting in ERPNext's workflows",
                     result_check=check_result),),
    build=_build,
    # Twice each working day, morning and afternoon.
    schedule=time(9, 0),
    slots=(time(9, 0), time(14, 0)),
    weekdays=frozenset(range(5)),
    card_cap_day=CARD_CAP_DAY,
    default_settings={"company": "", "wait_days": WAIT_DAYS},
    setting_bounds={"wait_days": (1, 15)},
    value_chars=VALUE_CHARS,
    card_noun="cards",
    updates_notice=True,
    subject_pattern=SUBJECTS,
    refusals=REFUSALS,
    readers=READERS,
    prefetch=_prefetch,
)
