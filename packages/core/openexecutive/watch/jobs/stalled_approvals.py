"""The stalled-approvals job: the approvals waiting in ERPNext's workflows
that have stalled, told to the principal.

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

No card, no model, no reason step: every line is code's. A run that would
reach more than ``BREAKER`` people once others are told still leaves the
principal's notice, with a note, and its audit row says so (``audit``
counts only).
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

from openexecutive.watch.registry import (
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
# reason code (runner.REASONS). Any other text is a failed read too. The
# contract's not_the_job words are left out: over MCP a wrong caller is
# refused before the read, in other words, so nothing is keyed on them.
REFUSALS: Mapping[str, str] = {
    "approvals_waiting reads who may act, so it needs role reads on this site (oe_connector_role_reads).":
        "approvals_role_reads_off",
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
SUBJECTS = r"Stalled approvals: (?:\d{1,3}|none now)"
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


# The read's own word that the site lists the job for them (its ``readers``).
# Only the principal is told here, so this is checked but not used.
SITE_READERS = "approvers"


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


def readers(found: Sequence[Stalled], team: Mapping[str, Person]) -> int:
    """How many team members would be told of these once each document's own
    people are (its requester, those it waits on and the others who may act):
    the breaker's count."""
    return len({team[s.email].id for f in found for s in f.item.people if s.email in team})


def notice_key(settings: Settings) -> str:
    return f"stalled:{settings['company']}"


def build(
    reads: Sequence[Mapping[str, Any]], settings: Settings, today: date, *, roster: Sequence[Person] = (),
    now: datetime | None = None, zone: tzinfo = UTC, hours: tuple[time, time] = (time(9), time(18)),
    still_open: bool = False,
) -> list[CardSpec | DraftSpec]:
    """The principal's "Stalled approvals" notice from the read and People
    (``roster``: the active team). ``still_open``: whether last run's notice
    is still open, so a run with nothing stalled rewrites it to say so
    rather than leave it standing."""
    [result] = reads
    items = waiting(result)
    team = team_by_address(roster)
    at = now if now is not None else datetime.combine(today, hours[0], tzinfo=zone)
    involved = {s.email for item in items for s in item.people if s.email in team}
    away = {e for e in involved if unavailable(team[e], today=today, now=at, zone=zone, hours=hours)}
    found = stalled(items, settings, today, team, away)
    counts = {
        "waiting": len(items),
        "stalled": len(found),
        "stalled_unavailable": sum(1 for f in found if f.away),
        "stalled_waiting": sum(1 for f in found if not f.away),
        "truncated": int(result.get("truncated") is True),
    }
    if not found:
        if not still_open:
            return []
        return [CardSpec(
            key=notice_key(settings), summary=TITLE, notes=(NONE_LINE,), subject=SUBJECT_NONE,
            to_principal=True, audit={**counts, "readers": 0, "breaker": 0},
        )]
    told = readers(found, team)
    tripped = told > BREAKER
    notes: list[str] = []
    if len(found) > NOTICE_MAX:
        notes.append(MORE_LINE.format(n=len(found) - NOTICE_MAX))
    if result.get("truncated") is True:
        notes.append(CUT_LINE)
    if tripped:
        notes.append(BREAKER_LINE)
    return [CardSpec(
        key=notice_key(settings),
        summary=TITLE,
        items=tuple(_row(f, team, away) for f in found[:NOTICE_MAX]),
        notes=tuple(notes),
        count=len(found),
        subject=SUBJECT.format(n=min(len(found), 999)),
        to_principal=True,
        audit={**counts, "shown": min(len(found), NOTICE_MAX), "readers": told, "breaker": int(tripped)},
    )]


def _now() -> datetime:
    return datetime.now(UTC)


def _build(reads: Sequence[Mapping[str, Any]], settings: Settings, today: date) -> list[CardSpec | DraftSpec]:
    """``build`` with this install's People, the time now, the company's time
    zone and working hours, and whether last run's notice is still open."""
    from openexecutive.briefing.top_three import working_hours
    from openexecutive.memory.workspace_settings import get_user_timezone
    from openexecutive.people.store import list_people
    from openexecutive.watch.runner import _still_open, dedup_key

    out = build(
        reads, settings, today, roster=list_people(), now=_now(), zone=get_user_timezone(), hours=working_hours(),
        still_open=_still_open(dedup_key(JOB_ID, notice_key(settings))),
    )
    counts = next((dict(s.audit) for s in out if isinstance(s, CardSpec) and s.audit), {})
    # Counts only: never a name, an address or a document.
    logger.info(
        "watch: job %s found %d stalled of %d waiting", JOB_ID, counts.get("stalled", 0), counts.get("waiting", 0),
    )
    return out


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
    card_cap_day=1,
    default_settings={"company": "", "wait_days": WAIT_DAYS},
    setting_bounds={"wait_days": (1, 15)},
    value_chars=VALUE_CHARS,
    card_noun="cards",
    updates_notice=True,
    subject_pattern=SUBJECTS,
    refusals=REFUSALS,
)
