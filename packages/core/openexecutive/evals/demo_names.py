"""The demo company's parties under their old names or their new ones.

The demo company is renaming 22 of its companies and 2 of its contacts. The
built-in eval scenarios name them as they were. A scenario that reads ERPNext
asks for the party by name, so once the demo is renamed, the old name finds
nothing there.

For one release, the built-in scenarios therefore run under whichever names
the demo has. ``demo_names_side`` decides which:

- ``EVAL_DEMO_NAMES=old`` or ``new`` sets it.
- Unset, or ``auto``, it reads the demo's own company documents
  (``company/docs/*.md``, which ``openexecutive demo-reset`` copies from the
  same demo's bundle). It answers ``new`` when they name any renamed party by
  its new name, and ``old`` otherwise. An install without those documents
  therefore keeps the scenarios as written.

``with_demo_names`` then rewrites every string in a scenario: full names
first, then the short forms the scenarios use, then the parties' web and mail
domains. Rachel Dunmore keeps her name.
A user's own scenarios are never rewritten, because they are the user's own
words.

Once the demo runs under the new names everywhere, the scenarios are renamed
in place and this module goes.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ENV_VAR = "EVAL_DEMO_NAMES"
SIDES = ("old", "new")

# (old, new). The demo's own rename table: 22 companies and two contacts.
RENAMES: tuple[tuple[str, str], ...] = (
    ("Brightline Builders", "Tarrowby Builders"),
    ("Kessler Elektrotechnik GmbH", "Quarvel Elektrotechnik GmbH"),
    ("Keystone Mechanical Contractors", "Torvane Mechanical Contractors"),
    ("Metro Transit Works", "Corlington Transit Works"),
    ("Lakeside Hospital Trust", "Wrenmoor Hospital Trust"),
    ("Riverbend School District", "Lindqvale School District"),
    ("Northgate Property Management", "Brandmoor Property Management"),
    ("Northgate Commercial Bank", "Corvane Commercial Bank"),
    ("Ohio Valley Commerce Bank", "Ellismere Commerce Bank"),
    ("Allegheny Mutual Fleet Insurance", "Brackwell Mutual Fleet Insurance"),
    ("Allegheny Fleet Sales", "Tovrin Fleet Sales"),
    ("Dunmore Packaging", "Pellard Packaging"),
    ("Allied Electric Supply", "Velkin Electric Supply"),
    ("Juniper Hotels Group", "Halvoran Hotels Group"),
    ("Crescent Bay Resort", "Quillamere Resort"),
    ("Evergreen Charter Schools", "Fennimoor Charter Schools"),
    ("Granite Peak Construction", "Tamberlyn Construction"),
    ("Maple Ridge Apartments", "Tessaly Row Apartments"),
    ("Redwood Clinics", "Varrow Clinics"),
    ("Tidewater Marina", "Saltreach Marina"),
    ("Valley Fresh Markets", "Pellowby Fresh Markets"),
    ("Zephyr Wind Services", "Galeholt Wind Services"),
    ("Rick Dunmore", "Rick Pellard"),
    ("Jonas Kessler", "Jonas Quarvel"),
)

# Short forms the scenarios use, each of exactly one renamed party. A bare
# "Northgate" is Northgate Property Management (the bank is always written in
# full), but not in "Northgate Supply", a company of the scenarios' own. Some
# short forms are left out on purpose:
# - "Dunmore": Rachel Dunmore stays.
# - "Allegheny": it starts two renamed names.
SHORT_FORMS: tuple[tuple[str, str], ...] = (
    ("Metro Transit", "Corlington Transit"),
    ("Metro", "Corlington"),
    ("Brightline", "Tarrowby"),
    ("Kessler", "Quarvel"),
    ("Keystone", "Torvane"),
    ("Lakeside", "Wrenmoor"),
    ("Riverbend", "Lindqvale"),
    ("Northgate", "Brandmoor"),
)
_NOT_AFTER = {"Northgate": " Supply"}

# The parties' web and mail domains: ``<slug>.example`` (and
# first.last@<slug>.example.com).
DOMAINS: tuple[tuple[str, str], ...] = (
    ("metrotransit", "corlingtontransit"),
    ("lakesidehospital", "wrenmoorhospital"),
    ("brightlinebuilders", "tarrowbybuilders"),
    ("keystonemech", "torvanemech"),
    ("kessler-elektro", "quarvel-elektro"),
    ("riverbendschools", "lindqvaleschools"),
    ("northgatepm", "brandmoorpm"),
    ("alleghenyfleet", "tovrinfleet"),
)


def _pattern(pairs: tuple[tuple[str, str], ...]) -> re.Pattern[str]:
    # Longest first, whole words only, so a full name wins over its short form.
    names = sorted((old for old, _ in pairs), key=len, reverse=True)
    alternatives = (
        re.escape(n) + (f"(?!{re.escape(_NOT_AFTER[n])})" if n in _NOT_AFTER else "") for n in names
    )
    return re.compile(r"(?<![\w-])(" + "|".join(alternatives) + r")(?![\w-])")


_FULL = dict(RENAMES)
_SHORT = dict(SHORT_FORMS)
_DOMAIN = dict(DOMAINS)
_FULL_RE = _pattern(RENAMES)
_SHORT_RE = _pattern(SHORT_FORMS)
_DOMAIN_RE = re.compile(
    r"(?<![\w-])(" + "|".join(re.escape(old) for old, _ in DOMAINS) + r")(?=\.example\b)"
)
_NEW_RE = re.compile("|".join(re.escape(new) for _, new in RENAMES))

# How much of the company documents to read. The demo writes a few dozen
# short files.
_MAX_DOCS = 200
_MAX_DOC_BYTES = 256 * 1024


def _snake(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


# The judge reads each quality criterion as its key with "_" as spaces
# (``judges``), so a criterion naming a party is renamed too, in its own
# snake_case: full names first, then short forms, each also with an "s"
# after it (a possessive, "brightlines_46_hours").
_SNAKE = {_snake(old): _snake(new) for old, new in (*RENAMES, *SHORT_FORMS)}
_SNAKE_RE = re.compile(
    r"(?<![a-z0-9])("
    + "|".join(
        re.escape(o) + ("(?!_supply)" if o == "northgate" else "")
        for o in sorted(_SNAKE, key=len, reverse=True)
    )
    + r")(?=s?(?:_|$))"
)


def renamed_key(key: str) -> str:
    """A snake_case quality criterion with every old name replaced."""
    return _SNAKE_RE.sub(lambda m: _SNAKE[m.group(1)], key)


def renamed_text(text: str) -> str:
    """``text`` with every old name replaced by its new one."""
    text = _FULL_RE.sub(lambda m: _FULL[m.group(1)], text)
    text = _SHORT_RE.sub(lambda m: _SHORT[m.group(1)], text)
    return _DOMAIN_RE.sub(lambda m: _DOMAIN[m.group(1)], text)


def _renamed(value: Any) -> Any:
    if isinstance(value, str):
        return renamed_text(value)
    if isinstance(value, list):
        return [_renamed(v) for v in value]
    if isinstance(value, dict):
        # Keys are the scenario's own field names: kept as written (its
        # quality criteria are renamed in with_demo_names).
        return {k: _renamed(v) for k, v in value.items()}
    return value


def with_demo_names(scenario: dict[str, Any], side: str) -> dict[str, Any]:
    """``scenario`` under the demo's ``side`` of the names. ``old`` returns it
    as it is; ``new`` returns a renamed copy, with the same ``id``."""
    if side != "new":
        return scenario
    out = _renamed(scenario)
    out["id"] = scenario.get("id")
    criteria = out.get("quality_criteria")
    if isinstance(criteria, dict):
        out["quality_criteria"] = {
            renamed_key(k) if isinstance(k, str) else k: v for k, v in criteria.items()
        }
    return out


def _docs_dir() -> Path | None:
    try:
        from openexecutive.config import get_settings

        return get_settings().company_profile_path.parent / "docs"
    except Exception:
        logger.debug("demo_names: no settings, so no company documents to read", exc_info=True)
        return None


def _docs_name_new(docs: Path) -> bool:
    if not docs.is_dir():
        return False
    for path in sorted(docs.glob("*.md"))[:_MAX_DOCS]:
        try:
            if not path.is_file() or path.is_symlink():
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(_MAX_DOC_BYTES)
        except OSError:
            continue
        if _NEW_RE.search(text):
            return True
    return False


def demo_names_side(docs: Path | None = None) -> str:
    """``old`` or ``new``: which names the built-in scenarios run under."""
    chosen = os.environ.get(ENV_VAR, "").strip().lower()
    if chosen in SIDES:
        return chosen
    if chosen not in ("", "auto"):
        logger.warning("%s=%r is not old, new or auto: reading the company documents", ENV_VAR, chosen)
    docs = docs if docs is not None else _docs_dir()
    return "new" if docs is not None and _docs_name_new(docs) else "old"
