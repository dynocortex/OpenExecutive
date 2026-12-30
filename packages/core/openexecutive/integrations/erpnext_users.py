"""Who an ERPNext result names, by address.

ERPNext names a user by their User ID, which is not always their address:
with random IDs (frappe/frappe#47933) the address is only in ``User.email``.
oe_connector keeps each ID where it was (``creators``, ``assigned_to``,
``importer``, ...) and sends ``users`` beside it: one row of ``id``,
``email`` and ``full_name`` per ID it names. OpenExecutive knows people by
address, so a card reads each ID through that list (``person``) before it
compares it with anyone. ``full_name`` is never read.

A result without ``users`` (oe_connector before it sent them) names people
by address, as before.
"""
from __future__ import annotations

from typing import Any

# A result without ``users``, told apart from one whose ``users`` is null.
NO_USERS: Any = object()
# ERPNext's own users, who have no address and are no one on People: known,
# and never anyone's address (oe_connector's users.STANDARD_USERS).
STANDARD_USERS = frozenset({"administrator", "guest"})
MAX_DESCRIBED = 50
_ID_MAX = 254


def addresses(value: Any) -> dict[str, str | None] | None:
    """``users`` as lower-cased ID → address (None where the user has
    none, or what it has is no address), or None when it isn't a list of at
    most ``MAX_DESCRIBED`` rows of exactly ``{id, email, full_name}``, each
    ID a string. The same ID in two spellings (oe_connector sends one row per
    ID as a result wrote it) is one user when both rows give the same
    address, and refuses the list when they don't."""
    if not isinstance(value, list) or len(value) > MAX_DESCRIBED:
        return None
    out: dict[str, str | None] = {}
    for row in value:
        if not isinstance(row, dict) or set(row) != {"id", "email", "full_name"}:
            return None
        user_id, email = row["id"], row["email"]
        if not isinstance(user_id, str) or not 0 < len(user_id) <= _ID_MAX:
            return None
        if email is not None and not isinstance(email, str):
            return None
        address = email if email is not None and "@" in email else None
        key = user_id.lower()
        if key in out and out[key] != address:
            return None
        out[key] = address
    return out


def table(checked: dict[str, Any]) -> dict[str, str | None] | None | Any:
    """A check result's ``users`` read for ``person``: ``NO_USERS`` when it
    has none, None when they are not in their shape (the card can't tell
    who anyone is), else ID → address."""
    if "users" not in checked:
        return NO_USERS
    return addresses(checked["users"])


def person(value: Any, users: Any) -> str | None:
    """The text a card keeps for the user ``value`` names, or None when it
    can't tell who that is, which leaves no card (never "someone else").

    - Administrator and Guest are kept as they are: known, no one on
      People, and never anyone's address.
    - With ``users``: the address of ``value``'s row, its ID matched in any
      case. An ID without a row, or whose row has no address, is unknown.
    - Without them (oe_connector before it sent them): ``value`` when it is
      itself an address; any other ID is unknown.
    """
    if not isinstance(value, str):
        return None
    if value.strip().lower() in STANDARD_USERS:
        return value
    if users is NO_USERS:
        return value if "@" in value else None
    if users is None:
        return None
    return users.get(value.lower())
