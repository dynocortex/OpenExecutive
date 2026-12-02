"""Party links: a person's own mail and meeting correspondents linked to the
ERPNext customers and suppliers they come from, by web domain.

The person's own list is read from ERPNext's ``party_domains`` tool, as their
own user, under the ``erpnext_caller.party_domains_as`` marker, at most once
a day when they open Home (``refresh``). Unattended code only matches
against the kept list and calls nothing.

- **Kept as their own data.** The list (domain, party type, name, title) is
  replaced whole on each complete read; a read that fails or is cut short
  leaves the last one. Past ``LIST_DAYS`` without a new read it isn't used,
  and no link shows, confirmed ones included. A refused read, or no ERPNext
  user for the person, ends all their links at once.
- **The install's own domains win first.** A domain that is the company's,
  or one of a teammate's, or a free-mail one, never labels mail: it is
  dropped when the list is kept and never matched.
- **Answers.** A "yes" (``confirmed``) for the parties ticked; a "no" that
  wins over the list for ``NO_DAYS``; a contact's party set by hand. A
  confirmed link whose party left the list is kept as stale for
  ``STALE_DAYS``, unused.
- **A link is a hint, never proof of who sent the mail.** Consumers label
  only mail the mail service authenticated, say "by web domain" until it is
  confirmed, and never act on a link.
- **Private.** Every row is the person's own; no route, turn or feed shows
  another person's. The process log carries counts only, never an address,
  a domain or a party name.

The contract with oe_connector is its ``party_domains_vector.json``, byte
copied to ``tests/fixtures/erpnext/``.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

TOOL = "party_domains"
PARTY_TYPES = ("Customer", "Supplier")
KIND_WORDS = {"Customer": "a customer", "Supplier": "a supplier"}
# The tool's own page and caps (the shared vector's).
PAGE = 2000
PAGES_MAX = 5
LEFT_OUT_KEYS = ("public_mail", "platform", "not_a_domain")
# A domain listed on more parties than this is shared (a platform or a
# placeholder) and left out.
PARTIES_PER_DOMAIN_MAX = 5
LIST_DAYS = 7
READ_EVERY = timedelta(hours=24)
NO_DAYS = 365
STALE_DAYS = 30
NAME_MAX = 140
DOMAIN_MAX = 253

Source = Literal["domain", "confirmed"]
# What a read can come to: the only words that reach the store, the audit
# row and the log.
OUTCOMES = frozenset({"ok", "refused", "failed", "cut", "started"})

# Beyond OpenExecutive's free-mail list: the big ISPs' and country variants'
# mail domains (as oe_connector's list has them), and website platforms many
# businesses share. A host equal to one, or under one, is never a party's.
EXTRA_PUBLIC_MAIL = frozenset({
    "yahoo.com.au", "outlook.co.uk", "outlook.ie", "outlook.de", "outlook.fr", "yahoo.de", "yahoo.fr",
    "live.co.uk", "live.com.au", "hotmail.ca", "yahoo.ca", "t-online.de", "orange.fr", "free.fr", "laposte.net",
    "libero.it", "naver.com", "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "cox.net", "charter.net",
    "earthlink.net", "btinternet.com", "sky.com", "virginmedia.com", "talktalk.net", "ntlworld.com",
    "bigpond.com", "bigpond.net.au", "optusnet.com.au", "iinet.net.au", "xtra.co.nz", "eircom.net", "shaw.ca",
    "rogers.com", "sympatico.ca", "videotron.ca",
})
SHARED_HOSTS = frozenset({
    "wixsite.com", "wix.com", "squarespace.com", "myshopify.com", "shopify.com", "wordpress.com", "blogspot.com",
    "blogger.com", "sites.google.com", "business.site", "godaddysites.com", "weebly.com", "webflow.io",
    "carrd.co", "github.io", "facebook.com", "fb.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
    "youtube.com", "tiktok.com", "linktr.ee", "yelp.com", "etsy.com", "ebay.com", "amazon.com",
    "onmicrosoft.com", "googleusercontent.com", "herokuapp.com", "netlify.app", "vercel.app",
})
# A second-level word under a two-letter country code: co.uk alone would
# match a whole country's mail.
_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "gov", "ac", "edu", "ne", "or", "go", "ltd", "plc", "gen"})

_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS party_domain_lists (
    person_id INTEGER NOT NULL,
    domain TEXT NOT NULL,
    party_type TEXT NOT NULL,
    party_name TEXT NOT NULL,
    title TEXT NOT NULL,
    PRIMARY KEY (person_id, domain, party_type, party_name)
);
CREATE TABLE IF NOT EXISTS party_list_reads (
    person_id INTEGER PRIMARY KEY,
    read_at TEXT,
    tried_at TEXT,
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS party_links (
    person_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    party_type TEXT NOT NULL,
    party_name TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL,
    answered_at TEXT NOT NULL,
    stale_since TEXT,
    PRIMARY KEY (person_id, key, party_type, party_name)
);
"""
# The tables a blank client slot wipes and Forget my links clears.
TABLES = ("party_domain_lists", "party_list_reads", "party_links")


@dataclass(frozen=True)
class Party:
    party_type: str
    party_name: str
    title: str


@dataclass(frozen=True)
class Link:
    """A party for an address or a contact, for code only. ``company`` stays
    empty: a party belongs to no company in ERPNext."""

    party_type: str
    party_name: str
    title: str
    source: Source
    company: str = ""


@dataclass(frozen=True)
class Match:
    """What an address's domain names: one link, or several parties until
    the person answers (``ambiguous``), and the domain it was matched on."""

    domain: str
    parties: tuple[Party, ...]
    confirmed: frozenset[Party]

    @property
    def link(self) -> Link | None:
        if len(self.parties) != 1:
            return None
        party = self.parties[0]
        return Link(party.party_type, party.party_name, party.title,
                    "confirmed" if party in self.confirmed else "domain")

    @property
    def ambiguous(self) -> bool:
        return len(self.parties) > 1


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _db(db_path: Path | None) -> Path:
    if db_path is not None:
        return db_path
    from openexecutive.people import store as people_store

    return people_store.DB_PATH


@contextmanager
def _conn(db_path: Path | None = None) -> Generator[sqlite3.Connection, None, None]:
    conn = sqlite3.connect(str(_db(db_path)), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Domains
# --------------------------------------------------------------------------- #


def is_host(value: object) -> bool:
    """A lowercase ASCII host of two labels or more: what the tool returns."""
    if not isinstance(value, str) or not value or len(value) > DOMAIN_MAX or value != value.lower():
        return False
    labels = value.split(".")
    return len(labels) >= 2 and all(_LABEL.fullmatch(label) for label in labels) and not labels[-1].isdigit()


def _country_second_level(host: str) -> bool:
    """``co.uk`` alone: it would match a whole country's mail."""
    labels = host.split(".")
    return len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SECOND_LEVEL


def under(host: str, domain: str) -> bool:
    """``host`` is ``domain`` or a host under it."""
    return host == domain or host.endswith("." + domain)


def _related(a: str, b: str) -> bool:
    return under(a, b) or under(b, a)


class TeamUnread(RuntimeError):
    """The team couldn't be read, so the install's own domains aren't known."""


def own_domains() -> frozenset[str]:
    """The install's own domains: the company's, and every teammate's
    non-free-mail domain. Never a party's. Raises ``TeamUnread`` when the
    team can't be read: nothing is kept or matched without them."""
    from openexecutive.people.identity import addresses_of, company_domains, derive_company_domains
    from openexecutive.people.store import list_people

    domains = set(company_domains())
    try:
        team = [p for p in list_people() if p.kind == "team"]
    except Exception as exc:
        raise TeamUnread("team") from exc
    addresses = [a for person in team for a in addresses_of(person)]
    domains |= derive_company_domains(addresses)
    return frozenset(domains)


def free_mail(host: str) -> bool:
    """OpenExecutive's own free-mail list, applied as well as the tool's."""
    from openexecutive.people.identity import FREEMAIL_DOMAINS

    return any(under(host, d) for d in (*FREEMAIL_DOMAINS, *EXTRA_PUBLIC_MAIL, *SHARED_HOSTS))


def _never_a_party(host: str, own: frozenset[str]) -> bool:
    return _country_second_level(host) or free_mail(host) or any(_related(host, d) for d in own)


# --------------------------------------------------------------------------- #
# The tool's answer (the shared vector's shape)
# --------------------------------------------------------------------------- #


def _plain(text: str) -> str:
    """One line of visible text: control, format (bidi, zero-width) and
    separator characters become a space, runs of space one, cut to
    ``NAME_MAX``."""
    out = "".join(" " if unicodedata.category(ch)[0] in "CZ" else ch for ch in text)
    return " ".join(out.split())[:NAME_MAX]


def _exact_name(name: str) -> bool:
    """An ERPNext name kept as it is: no control, format or separator
    character but the plain space, no edge spaces, within ``NAME_MAX``."""
    return (
        0 < len(name) <= NAME_MAX and name == name.strip()
        and all(ch == " " or unicodedata.category(ch)[0] not in "CZ" for ch in name)
    )


class BadAnswer(ValueError):
    """The tool's answer isn't the contract's shape: nothing of it is kept."""


def parse_page(raw: Any, party_type: str, start: int) -> tuple[list[tuple[str, Party]], int | None]:
    """One page's (domain, party) pairs and the next start, or ``BadAnswer``.
    Exact keys, the party type echoed, every domain a host, the paging
    consistent with the start asked for."""
    if not isinstance(raw, dict) or set(raw) != {"party_type", "parties", "left_out", "truncated", "next_start", "as_of"}:
        raise BadAnswer("keys")
    if raw["party_type"] != party_type or not isinstance(raw["parties"], list) or len(raw["parties"]) > PAGE:
        raise BadAnswer("party_type or parties")
    left_out = raw["left_out"]
    if not isinstance(left_out, dict) or set(left_out) != set(LEFT_OUT_KEYS) or not all(
        type(v) is int and v >= 0 for v in left_out.values()
    ):
        raise BadAnswer("left_out")
    truncated, next_start = raw["truncated"], raw["next_start"]
    if truncated is True:
        if type(next_start) is not int or next_start != start + PAGE:
            raise BadAnswer("next_start")
    elif truncated is not False or next_start is not None:
        raise BadAnswer("truncated")
    if not isinstance(raw["as_of"], str):
        raise BadAnswer("as_of")
    pairs: list[tuple[str, Party]] = []
    for row in raw["parties"]:
        if not isinstance(row, dict) or set(row) != {"name", "title", "domains"}:
            raise BadAnswer("party keys")
        name, title, domains = row["name"], row["title"], row["domains"]
        if not isinstance(name, str) or not name.strip() or not isinstance(title, str) or not isinstance(domains, list):
            raise BadAnswer("party fields")
        if not 1 <= len(domains) <= 3 or not all(is_host(d) for d in domains):
            raise BadAnswer("domains")
        if not _exact_name(name):
            # The name is ERPNext's key: never rewritten. One carrying hidden
            # or control characters is left out of the list.
            continue
        party = Party(party_type, name, _plain(title) or name)
        pairs.extend((d, party) for d in domains)
    return pairs, next_start if truncated else None


# --------------------------------------------------------------------------- #
# The kept list
# --------------------------------------------------------------------------- #


def keep(person_id: int, pairs: Iterable[tuple[str, Party]], db_path: Path | None = None,
         claim: str | None = None) -> int:
    """Replace the person's list with a complete read: own, team and
    free-mail domains dropped, a domain on more than
    ``PARTIES_PER_DOMAIN_MAX`` parties left out as shared. Returns how many
    domains are kept. A domain link whose party left follows the list; a
    confirmed one is marked stale."""
    own = own_domains()
    by_domain: dict[str, dict[tuple[str, str], Party]] = {}
    for domain, party in pairs:
        if not _never_a_party(domain, own):
            # One row a (domain, type, name): the first title read wins.
            by_domain.setdefault(domain, {}).setdefault((party.party_type, party.party_name), party)
    kept_parties = {d: set(ps.values()) for d, ps in by_domain.items()}
    kept = {d: ps for d, ps in kept_parties.items() if len(ps) <= PARTIES_PER_DOMAIN_MAX}
    now = _iso(_now())
    with _conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if claim is not None:
            row = conn.execute(
                "SELECT tried_at, outcome FROM party_list_reads WHERE person_id = ?", (person_id,),
            ).fetchone()
            if row is None or row["outcome"] != "started" or row["tried_at"] != claim:
                # Forgotten, archived or read again meanwhile: this read is stale.
                raise Superseded("claim")
        conn.execute("DELETE FROM party_domain_lists WHERE person_id = ?", (person_id,))
        conn.executemany(
            "INSERT INTO party_domain_lists (person_id, domain, party_type, party_name, title) VALUES (?, ?, ?, ?, ?)",
            [(person_id, d, p.party_type, p.party_name, p.title) for d, ps in kept.items() for p in ps],
        )
        conn.execute(
            "INSERT INTO party_list_reads (person_id, read_at, tried_at, outcome) VALUES (?, ?, ?, 'ok') "
            "ON CONFLICT(person_id) DO UPDATE SET read_at = excluded.read_at, tried_at = excluded.tried_at, "
            "outcome = 'ok'",
            (person_id, now, now),
        )
        _mark_stale(conn, person_id, kept, now)
    return len(kept)


class Superseded(RuntimeError):
    """The read's claim was taken back (Forget, archive) before it was kept."""


def _mark_stale(conn: sqlite3.Connection, person_id: int, kept: dict[str, set[Party]], now: str) -> None:
    """A yes whose party left the list (or whose domain left it) is stale; one
    back on the list within ``STALE_DAYS`` is live again without asking."""
    listed = {p for ps in kept.values() for p in ps}
    rows = conn.execute(
        "SELECT key, party_type, party_name, title, stale_since FROM party_links "
        "WHERE person_id = ? AND answer IN ('yes', 'hand')", (person_id,),
    ).fetchall()
    for row in rows:
        party = Party(row["party_type"], row["party_name"], row["title"])
        key = row["key"]
        live = (
            party in kept.get(key[len("domain:"):], set()) if key.startswith("domain:")
            else any(p.party_type == party.party_type and p.party_name == party.party_name for p in listed)
        )
        stale = None if live else (row["stale_since"] or now)
        conn.execute(
            "UPDATE party_links SET stale_since = ? WHERE person_id = ? AND key = ? AND party_type = ? "
            "AND party_name = ?", (stale, person_id, key, row["party_type"], row["party_name"]),
        )


def note_tried(person_id: int, outcome: str, db_path: Path | None = None) -> None:
    """A read that didn't complete: the last list stays. A refused read (or
    no ERPNext user for the person) ends all their links at once."""
    if outcome not in OUTCOMES:
        outcome = "failed"
    now = _iso(_now())
    with _conn(db_path) as conn:
        conn.execute(
            "INSERT INTO party_list_reads (person_id, read_at, tried_at, outcome) VALUES (?, NULL, ?, ?) "
            "ON CONFLICT(person_id) DO UPDATE SET tried_at = excluded.tried_at, outcome = excluded.outcome",
            (person_id, now, outcome),
        )
        if outcome == "refused":
            conn.execute("DELETE FROM party_domain_lists WHERE person_id = ?", (person_id,))
            conn.execute(
                "UPDATE party_links SET stale_since = COALESCE(stale_since, ?) WHERE person_id = ? "
                "AND answer IN ('yes', 'hand')", (now, person_id),
            )


def claim(person_id: int, db_path: Path | None = None, now: datetime | None = None) -> str | None:
    """Take the day's one read for the person in one statement, across
    workers: the claim's time, or None when a read was tried in the last
    ``READ_EVERY``."""
    moment = now or _now()
    stamp = _iso(moment)
    cut = _iso(moment - READ_EVERY)
    with _conn(db_path) as conn:
        changed = conn.execute(
            "INSERT INTO party_list_reads (person_id, read_at, tried_at, outcome) VALUES (?, NULL, ?, 'started') "
            "ON CONFLICT(person_id) DO UPDATE SET tried_at = excluded.tried_at, outcome = 'started' "
            "WHERE party_list_reads.tried_at IS NULL OR party_list_reads.tried_at < ?",
            (person_id, stamp, cut),
        ).rowcount
    return stamp if changed else None


def due(person_id: int, db_path: Path | None = None, now: datetime | None = None) -> bool:
    """Whether a read may be tried now: at most once in ``READ_EVERY``,
    whatever came of the last try."""
    with _conn(db_path) as conn:
        row = conn.execute("SELECT tried_at FROM party_list_reads WHERE person_id = ?", (person_id,)).fetchone()
    tried = _parse(row["tried_at"]) if row else None
    return tried is None or (now or _now()) - tried >= READ_EVERY


def _list_fresh(conn: sqlite3.Connection, person_id: int, now: datetime) -> bool:
    row = conn.execute("SELECT read_at, outcome FROM party_list_reads WHERE person_id = ?", (person_id,)).fetchone()
    if row is None or row["outcome"] == "refused":
        return False
    read_at = _parse(row["read_at"])
    return read_at is not None and now - read_at <= timedelta(days=LIST_DAYS)


# --------------------------------------------------------------------------- #
# Matching (code only)
# --------------------------------------------------------------------------- #


def _domain_of(address: str | None) -> str | None:
    from openexecutive.people.identity import split_address

    parts = split_address(address)
    return parts[1].rstrip(".") if parts else None


def _teammate(address: str) -> bool:
    from openexecutive.people.identity import resolve_email_sender

    try:
        return resolve_email_sender(address) is not None
    except Exception:
        logger.warning("party_links: couldn't resolve a sender", exc_info=True)
        return True


def in_use(person_id: int) -> bool:
    """Links are live and cover this person now: every read of their links
    goes through this, so turning the switch off, Act as me off, or the
    person inactive or demo stops every label at once."""
    from openexecutive.people.store import get_person

    try:
        return live() and covers(get_person(int(person_id)))
    except Exception:
        logger.warning("party_links: couldn't check who links cover", exc_info=True)
        return False


def match(person_id: int, address: str | None, db_path: Path | None = None,
          now: datetime | None = None, *, own: frozenset[str] | None = None, checked: bool = False) -> Match | None:
    """What the person's kept list names for ``address``, or None. The
    address's domain matches a listed domain when it is that domain or under
    it (the most specific wins), never the reverse; never for a team
    member's address, one on the install's own domains or a free-mail one;
    a "no" wins over the list."""
    host = _domain_of(address)
    if host is None or not is_host(host) or not (checked or in_use(person_id)):
        return None
    if own is None:
        try:
            own = own_domains()
        except TeamUnread:
            return None
    if _never_a_party(host, own) or _teammate(str(address)):
        return None
    moment = now or _now()
    with _conn(db_path) as conn:
        if not _list_fresh(conn, person_id, moment):
            return None
        rows = conn.execute(
            "SELECT domain, party_type, party_name, title FROM party_domain_lists WHERE person_id = ?",
            (person_id,),
        ).fetchall()
        matching = [r for r in rows if under(host, r["domain"])]
        if not matching:
            return None
        domain = max((r["domain"] for r in matching), key=len)
        parties = {Party(r["party_type"], r["party_name"], r["title"]) for r in matching if r["domain"] == domain}
        answers = conn.execute(
            "SELECT party_type, party_name, answer, answered_at, stale_since FROM party_links "
            "WHERE person_id = ? AND key = ?", (person_id, "domain:" + domain),
        ).fetchall()
    noes = {(a["party_type"], a["party_name"]) for a in answers
            if a["answer"] == "no" and _within(a["answered_at"], NO_DAYS, moment)}
    yeses = {(a["party_type"], a["party_name"]) for a in answers if a["answer"] == "yes" and not a["stale_since"]}
    left = tuple(sorted((p for p in parties if (p.party_type, p.party_name) not in noes),
                        key=lambda p: (p.party_type, p.party_name)))
    if not left:
        return None
    confirmed = frozenset(p for p in left if (p.party_type, p.party_name) in yeses)
    if confirmed and len(left) > 1:
        # The person ticked some of the parties: only those stand.
        left = tuple(p for p in left if p in confirmed)
    return Match(domain, left, confirmed)


def _within(value: str | None, days: int, now: datetime) -> bool:
    when = _parse(value)
    return when is not None and now - when <= timedelta(days=days)


def party_for(person_id: int, address: str | None, db_path: Path | None = None) -> Link | None:
    """The one party ``address`` belongs to for this person, or None (no
    match, or several parties until they answer). A hint, never proof."""
    found = match(person_id, address, db_path)
    return found.link if found else None


def contact_link(person_id: int, contact_id: int, db_path: Path | None = None) -> Link | None:
    """A contact's party set by hand, while that party is on the person's
    fresh list."""
    if not in_use(person_id):
        return None
    with _conn(db_path) as conn:
        if not _list_fresh(conn, person_id, _now()):
            return None
        row = conn.execute(
            "SELECT party_type, party_name, title FROM party_links WHERE person_id = ? AND key = ? "
            "AND answer = 'hand' AND stale_since IS NULL", (person_id, f"contact:{contact_id}"),
        ).fetchone()
    return Link(row["party_type"], row["party_name"], row["title"], "confirmed") if row else None


def domains_for(person_id: int, party_type: str, party_name: str, db_path: Path | None = None) -> list[str]:
    """The domains the person's fresh list gives a party, less those they
    said no to and any that is now the install's own or public mail."""
    if not in_use(person_id):
        return []
    try:
        own = own_domains()
    except TeamUnread:
        return []
    moment = _now()
    with _conn(db_path) as conn:
        if not _list_fresh(conn, person_id, moment):
            return []
        rows = conn.execute(
            "SELECT domain FROM party_domain_lists WHERE person_id = ? AND party_type = ? AND party_name = ? "
            "ORDER BY domain", (person_id, party_type, party_name),
        ).fetchall()
        noes = {r["key"][len("domain:"):] for r in conn.execute(
            "SELECT key, answered_at FROM party_links WHERE person_id = ? AND party_type = ? AND party_name = ? "
            "AND answer = 'no'", (person_id, party_type, party_name),
        ).fetchall() if _within(r["answered_at"], NO_DAYS, moment)}
    return [r["domain"] for r in rows if r["domain"] not in noes and not _never_a_party(r["domain"], own)]


def listed(person_id: int, db_path: Path | None = None) -> list[Party]:
    """The parties on the person's fresh list, for setting a contact's link
    by hand."""
    if not in_use(person_id):
        return []
    with _conn(db_path) as conn:
        if not _list_fresh(conn, person_id, _now()):
            return []
        rows = conn.execute(
            "SELECT DISTINCT party_type, party_name, title FROM party_domain_lists WHERE person_id = ? "
            "ORDER BY title, party_name", (person_id,),
        ).fetchall()
    return [Party(r["party_type"], r["party_name"], r["title"]) for r in rows]


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #


def answer(person_id: int, domain: str, yes: Iterable[Party], no: Iterable[Party],
           db_path: Path | None = None) -> bool:
    """The person's answer about a domain: a yes for each party ticked, a no
    for each other one offered. Only about a domain and parties on their
    own fresh list; titles are the list's. Returns whether it was kept."""
    if not is_host(domain):
        return False
    now = _iso(_now())
    with _conn(db_path) as conn:
        if not _list_fresh(conn, person_id, _now()):
            return False
        on_list = {
            (r["party_type"], r["party_name"]): r["title"] for r in conn.execute(
                "SELECT party_type, party_name, title FROM party_domain_lists WHERE person_id = ? AND domain = ?",
                (person_id, domain),
            ).fetchall()
        }
        words = [*((p, "yes") for p in yes), *((p, "no") for p in no)]
        if not words or any((p.party_type, p.party_name) not in on_list for p, _w in words):
            return False
        for given, word in words:
            party = Party(given.party_type, given.party_name, on_list[(given.party_type, given.party_name)])
            conn.execute(
                "INSERT INTO party_links (person_id, key, party_type, party_name, title, answer, answered_at, "
                "stale_since) VALUES (?, ?, ?, ?, ?, ?, ?, NULL) ON CONFLICT(person_id, key, party_type, party_name) "
                "DO UPDATE SET title = excluded.title, answer = excluded.answer, answered_at = excluded.answered_at, "
                "stale_since = NULL",
                (person_id, "domain:" + domain, party.party_type, party.party_name, party.title, word, now),
            )
    return True


def set_contact_link(person_id: int, contact_id: int, party: Party | None, db_path: Path | None = None) -> bool:
    """Set (or clear, with None) a contact's party by hand, from the person's
    own fresh list only. Returns whether it was set or cleared."""
    key = f"contact:{contact_id}"
    with _conn(db_path) as conn:
        if party is None:
            conn.execute("DELETE FROM party_links WHERE person_id = ? AND key = ?", (person_id, key))
            return True
        row = conn.execute(
            "SELECT title FROM party_domain_lists WHERE person_id = ? AND party_type = ? AND party_name = ? LIMIT 1",
            (person_id, party.party_type, party.party_name),
        ).fetchone() if _list_fresh(conn, person_id, _now()) else None
        if row is None:
            return False
        party = Party(party.party_type, party.party_name, row["title"])
        conn.execute("DELETE FROM party_links WHERE person_id = ? AND key = ?", (person_id, key))
        conn.execute(
            "INSERT INTO party_links (person_id, key, party_type, party_name, title, answer, answered_at) "
            "VALUES (?, ?, ?, ?, ?, 'hand', ?)",
            (person_id, key, party.party_type, party.party_name, party.title, _iso(_now())),
        )
    return True


def answered(person_id: int, domain: str, db_path: Path | None = None) -> set[tuple[str, str]]:
    """The parties the person already answered about on ``domain`` (yes or
    a no still standing): a card isn't offered for them again."""
    moment = _now()
    with _conn(db_path) as conn:
        rows = conn.execute(
            "SELECT party_type, party_name, answer, answered_at FROM party_links WHERE person_id = ? AND key = ?",
            (person_id, "domain:" + domain),
        ).fetchall()
    return {(r["party_type"], r["party_name"]) for r in rows
            if r["answer"] == "yes" or _within(r["answered_at"], NO_DAYS, moment)}


# --------------------------------------------------------------------------- #
# Retention and erasure
# --------------------------------------------------------------------------- #


def prune(db_path: Path | None = None, now: datetime | None = None) -> int:
    """Delete what has outlived its time: a list not read for ``LIST_DAYS``,
    a no past ``NO_DAYS``, a stale link past ``STALE_DAYS``. Returns rows
    deleted."""
    moment = now or _now()
    list_cut = _iso(moment - timedelta(days=LIST_DAYS))
    with _conn(db_path) as conn:
        # Under the write lock, as keep and forget are: a list kept between
        # the select and the deletes is never wiped.
        conn.execute("BEGIN IMMEDIATE")
        stale_people = [r["person_id"] for r in conn.execute(
            "SELECT person_id FROM party_list_reads WHERE read_at IS NULL OR read_at < ?", (list_cut,),
        ).fetchall()]
        deleted = 0
        now_text = _iso(moment)
        for person_id in stale_people:
            deleted += conn.execute("DELETE FROM party_domain_lists WHERE person_id = ?", (person_id,)).rowcount
            # Their access can't be told: their links go stale like a party's
            # that left, and are deleted STALE_DAYS on.
            conn.execute(
                "UPDATE party_links SET stale_since = COALESCE(stale_since, ?) WHERE person_id = ? "
                "AND answer IN ('yes', 'hand')", (now_text, person_id),
            )
        deleted += conn.execute(
            "DELETE FROM party_list_reads WHERE (read_at IS NULL OR read_at < ?) AND tried_at < ?",
            (list_cut, _iso(moment - READ_EVERY)),
        ).rowcount
        deleted += conn.execute(
            "DELETE FROM party_links WHERE answer = 'no' AND answered_at < ?",
            (_iso(moment - timedelta(days=NO_DAYS)),),
        ).rowcount
        deleted += conn.execute(
            "DELETE FROM party_links WHERE stale_since IS NOT NULL AND stale_since < ?",
            (_iso(moment - timedelta(days=STALE_DAYS)),),
        ).rowcount
    return deleted


def forget(person_id: int, db_path: Path | None = None) -> None:
    """Forget my links, and archiving: the person's list, links and answers.
    The day's read claim stays (no list, no outcome), so forgetting never
    starts another read, and one in flight is not kept (``keep``'s claim)."""
    with _conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM party_domain_lists WHERE person_id = ?", (person_id,))
        conn.execute("DELETE FROM party_links WHERE person_id = ?", (person_id,))
        conn.execute(
            "UPDATE party_list_reads SET read_at = NULL, outcome = 'forgotten' WHERE person_id = ?", (person_id,),
        )


_last_prune: list[datetime] = []
# The prune tasks running, held so none is collected mid-run.
_prune_tasks: set[asyncio.Task[Any]] = set()
PRUNE_EVERY = timedelta(hours=6)


def maybe_prune(now: datetime) -> bool:
    """The scheduler's hook: ``prune`` in a worker thread, at most every
    ``PRUNE_EVERY``. Never raises."""
    if _last_prune and now - _last_prune[0] < PRUNE_EVERY:
        return False
    _last_prune[:] = [now]
    try:
        task = asyncio.get_running_loop().create_task(asyncio.to_thread(prune))
        _prune_tasks.add(task)
        task.add_done_callback(_prune_tasks.discard)
    except Exception:
        logger.warning("party_links: couldn't start the prune", exc_info=True)
        return False
    return True



# --------------------------------------------------------------------------- #
# Who links cover, and the read
# --------------------------------------------------------------------------- #

# oe_connector's refusals that end a person's links at once (the shared
# vector's ``refusals`` with ``ends_links``): no ERPNext user for them, or an
# email that is ERPNext's service user's. Anything else (the switch off, a
# page past the last, a caller this install misconfigured, a timeout) is a
# failed read that keeps the last list.
REFUSED_TEXTS: frozenset[str] = frozenset({
    "This person has no ERPNext user with their email, so ERPNext shares nothing with them. "
    "Say you cannot look it up for them.",
    "This person's email belongs to ERPNext's OpenExecutive service user, so ERPNext shares nothing with them. "
    "Say you cannot look it up for them.",
})
CALL_TIMEOUT_S = 20.0
_in_flight: set[int] = set()


def mode() -> str:
    from openexecutive.config import get_settings

    return str(get_settings().erpnext_party_links)


def live() -> bool:
    """Links are on here and the tool is pinned (until the pin pair, it is not)."""
    from openexecutive.orchestrator import erpnext_tool_pin

    return mode() != "off" and TOOL in erpnext_tool_pin.TOOL_DIGESTS


def covers(person: Any) -> bool:
    """Whether links cover ``person``: switched on for them (the principal,
    or every team member under ``all``), active, on the team, not demo, with
    an email, and Act as me allowed and on for them."""
    from openexecutive.delegation.settings import can_delegate, is_enabled

    setting = mode()
    if setting == "off" or person is None or getattr(person, "id", None) is None:
        return False
    if setting == "principal" and getattr(person, "is_principal", False) is not True:
        return False
    email = getattr(person, "email", None)
    if (
        getattr(person, "demo", False) or getattr(person, "active", False) is not True
        or not isinstance(email, str) or "@" not in email
    ):
        return False
    try:
        return bool(can_delegate(person) and is_enabled(int(person.id)))
    except Exception:
        logger.warning("party_links: couldn't read Act as me", exc_info=True)
        return False


def request_is_theirs(person: Any, caller: Any) -> bool:
    """The request is proven to be ``person``'s: for the principal as other
    person-only routes check it (``verified.caller_refusal``); for a teammate
    only by their own signed sign-in, as a ``user`` caller with their email,
    never local login's open or operator modes."""
    from openexecutive.api.caller import signing_on
    from openexecutive.delegation.verified import caller_refusal
    from openexecutive.people.identity import normalize_address

    email = normalize_address(getattr(person, "email", None))
    if not email or caller_refusal(caller, email) is not None:
        return False
    if getattr(person, "is_principal", False) is True:
        return True
    return (
        signing_on() and getattr(caller, "kind", None) == "user"
        and normalize_address(getattr(caller, "email", None)) == email
    )


async def _page(person: Any, party_type: str, start: int) -> Any:
    """One page, as the person, under the marker: the parsed JSON, or a
    string saying why not (``refused`` or ``failed``)."""
    import asyncio
    import json

    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.mcp_gateway import gateway_server_names, get_active_gateway
    from openexecutive.prompts.connected_systems import ERPNEXT_SERVER

    gateway = get_active_gateway()
    if gateway is None or ERPNEXT_SERVER not in gateway_server_names(gateway):
        return "failed"
    arguments: dict[str, Any] = {"party_type": party_type, "start": start}
    try:
        with erpnext_caller.party_domains_as(arguments, person):
            raw = await asyncio.wait_for(
                gateway.call_tool({"name": erpnext_caller.PARTY_DOMAINS_TOOL, "arguments": arguments}),
                timeout=CALL_TIMEOUT_S,
            )
    except erpnext_caller.WatchRefused:
        return "failed"
    except Exception:
        logger.warning("party_links: a page couldn't be read")
        return "failed"
    # oe_connector sends a refusal as a tool error whose text is the bare
    # sentence, and the gateway hands that text back as it is: the whole
    # text, matched against the vector's words, ends links.
    if isinstance(raw, str) and raw.strip() in REFUSED_TEXTS:
        return "refused"
    try:
        result = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return "failed"
    if not isinstance(result, dict):
        return "failed"
    if "error" in result:
        return "refused" if str(result.get("error") or "").strip() in REFUSED_TEXTS else "failed"
    return result


async def read_list(person: Any, claimed: str | None = None) -> tuple[str, int]:
    """Read the person's whole list (both party types, at most ``PAGES_MAX``
    pages each) and keep it when complete. Returns (outcome, domains kept):
    ``ok``, ``refused`` (their links end), ``failed`` or ``cut`` (the last
    list stays)."""
    from openexecutive.people.store import get_person

    person_id = int(person.id)
    pairs: list[tuple[str, Party]] = []
    for party_type in PARTY_TYPES:
        start: int | None = 0
        pages = 0
        while start is not None:
            if pages == PAGES_MAX:
                await asyncio.to_thread(note_tried, person_id, "cut")
                return "cut", 0
            raw = await _page(person, party_type, start)
            if isinstance(raw, str):
                outcome = raw if raw in OUTCOMES else "failed"
                await asyncio.to_thread(note_tried, person_id, outcome)
                return outcome, 0
            try:
                found, start = parse_page(raw, party_type, start)
            except BadAnswer as exc:
                logger.warning("party_links: an answer wasn't the contract's shape (%s)", exc)
                await asyncio.to_thread(note_tried, person_id, "failed")
                return "failed", 0
            pairs.extend(found)
            pages += 1
    # Read again: the person may have changed while the pages were read.
    def still_theirs() -> bool:
        fresh = get_person(person_id)
        return fresh is not None and covers(fresh) and (fresh.email or "").lower() == (person.email or "").lower()

    if not await asyncio.to_thread(still_theirs):
        await asyncio.to_thread(note_tried, person_id, "failed")
        return "failed", 0
    try:
        return "ok", await asyncio.to_thread(keep, person_id, pairs, None, claimed)
    except Superseded:
        return "failed", 0
    except TeamUnread:
        await asyncio.to_thread(note_tried, person_id, "failed")
        return "failed", 0
    except sqlite3.Error:
        logger.warning("party_links: the list couldn't be kept", exc_info=True)
        await asyncio.to_thread(note_tried, person_id, "failed")
        return "failed", 0


def _ready(person_id: int, caller: Any) -> tuple[Any, str] | None:
    """(person, claim) when a read may start now for ``person_id``: links
    live and covering them, the request proven theirs, and the day's read
    claimed (``claim``). In a worker thread: SQLite only."""
    from openexecutive.people.store import get_person

    if not live():
        return None
    person = get_person(int(person_id))
    if person is None or person.id is None or not covers(person) or not request_is_theirs(person, caller):
        return None
    if not due(int(person.id)):
        return None
    claimed = claim(int(person.id))
    return (person, claimed) if claimed else None


async def refresh_after_home(person_id: int, caller: Any) -> bool:
    """Home's trigger, run after Home has answered (a background task):
    read the person's list as them when ``_ready`` allows. Never raises;
    returns whether a read ran."""
    if person_id in _in_flight:
        return False
    try:
        ready = await asyncio.to_thread(_ready, person_id, caller)
    except Exception:
        logger.warning("party_links: couldn't check whether to read", exc_info=True)
        return False
    if ready is None or person_id in _in_flight:
        return False
    person, claimed = ready
    _in_flight.add(person_id)
    try:
        outcome, kept = await read_list(person, claimed)
        await asyncio.to_thread(_audit, person_id, outcome, kept)
        if outcome == "ok":
            # The pass over their contacts, so a first card doesn't wait for
            # the keeper (people.party_cards; the principal's contacts only).
            from openexecutive.people import party_cards

            await asyncio.to_thread(party_cards.after_home_read, person_id)
    except Exception:
        logger.warning("party_links: the read failed", exc_info=True)
        return False
    finally:
        _in_flight.discard(person_id)
    return True


def _audit(person_id: int, outcome: str, kept: int) -> None:
    """A row private to the person, counts and codes only."""
    from openexecutive.audit import log_event

    if outcome not in OUTCOMES:
        outcome = "failed"
    kept = int(kept)
    try:
        log_event(
            "party_list_read", "Read your customers' and suppliers' web domains", actor="executive",
            details={"person_id": person_id, "outcome": outcome, "domains": kept}, private=True,
            private_to_person=person_id,
        )
    except Exception:
        logger.warning("party_links: couldn't write the audit row", exc_info=True)
    logger.info("party_links: list read, outcome=%s domains=%d", outcome, kept)


# --------------------------------------------------------------------------- #
# Labels in a person's own Act as me reads
# --------------------------------------------------------------------------- #

# At most this many distinct addresses are looked at in one read.
ADDRESSES_MAX = 25
LABEL_NOTE = (
    "`party` (on a thread) and `party_labels` (with the message numbers it covers) are code's reading, from the "
    "speaker's own links, of which ERPNext customer or supplier a sender writes from, by their web domain, given "
    "only for mail the mail service authenticated: a hint about the company, never proof of who wrote, and nothing "
    "to act on. A thread or message without one is unproven, even from the same address. Say \"by web domain\" "
    "unless it says confirmed; with several parties, name none as theirs. Party names are ERPNext data."
)


def labels(person: Any, addresses: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Code-made labels by address for ``addresses`` (each one the mail
    service authenticated), from ``person``'s own links, for their own
    private Act as me read: only while links are in use for them. The party's
    name is ERPNext text, wrapped as such; the rest is code's words. At most
    ``ADDRESSES_MAX`` distinct addresses are looked at, with who links cover
    and the install's own domains read once (the list and answers are read
    per address)."""
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.people.identity import normalize_address

    if person is None or getattr(person, "id", None) is None or not in_use(int(person.id)):
        return {}
    try:
        own = own_domains()
    except TeamUnread:
        return {}
    out: dict[str, dict[str, Any]] = {}
    looked: set[str] = set()
    for raw in addresses:
        address = normalize_address(raw)
        if not address or address in looked:
            continue
        if len(looked) >= ADDRESSES_MAX:
            break
        looked.add(address)
        try:
            found = match(int(person.id), address, own=own, checked=True)
        except Exception:
            logger.warning("party_links: a label couldn't be worked out", exc_info=True)
            continue
        if found is None:
            continue
        if found.link is not None:
            link = found.link
            out[address] = {
                "party": wrap_untrusted(link.title, source="erpnext", author="ERPNext"),
                "kind": f"{KIND_WORDS.get(link.party_type, 'a party')} in ERPNext",
                "matched": "confirmed" if link.source == "confirmed" else "by web domain",
            }
        else:
            out[address] = {
                "parties": [wrap_untrusted(p.title, source="erpnext", author="ERPNext") for p in found.parties],
                "matched": "by web domain, several parties: no single one is theirs",
            }
    return out
