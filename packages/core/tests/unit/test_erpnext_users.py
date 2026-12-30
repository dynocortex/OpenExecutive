"""Who an ERPNext check names, read by address through its ``users``
(``integrations.erpnext_users``)."""
from __future__ import annotations

from typing import Any

import pytest

from openexecutive.integrations import erpnext_users
from openexecutive.integrations.erpnext_users import NO_USERS, person, table


def _users(*rows: tuple[str, str | None]) -> list[dict[str, Any]]:
    return [{"id": i, "email": e, "full_name": "x***"} for i, e in rows]


def test_an_id_is_read_through_its_row_in_any_case() -> None:
    users = table({"users": _users(("8C41F0a2d9", "ann@co.example"))})
    assert person("8c41f0a2d9", users) == "ann@co.example"
    assert person("8C41F0A2D9", users) == "ann@co.example"


@pytest.mark.parametrize("value", ["5d0e2f7b13", "gone@co.example"])
def test_an_id_without_a_row_or_an_address_is_unknown(value: str) -> None:
    users = table({"users": _users(("gone@co.example", None))})
    assert person(value, users) is None


@pytest.mark.parametrize("value", ["Administrator", "administrator", "Guest"])
def test_administrator_and_guest_are_known_and_never_an_address(value: str) -> None:
    for users in (NO_USERS, table({"users": _users(("Administrator", None))}), table({"users": []})):
        assert person(value, users) == value


def test_without_users_only_an_address_is_read() -> None:
    assert table({"summary": {}}) is NO_USERS
    assert person("ann@co.example", NO_USERS) == "ann@co.example"
    assert person("8c41f0a2d9", NO_USERS) is None
    assert person(7, NO_USERS) is None


@pytest.mark.parametrize("users", [
    None, "x", {"id": "a"},
    [{"id": "a", "email": "a@co.example"}],
    [{"id": "a", "email": "a@co.example", "full_name": "x", "role": "y"}],
    [{"id": 7, "email": "a@co.example", "full_name": "x"}],
    [{"id": "a", "email": 7, "full_name": "x"}],
    # One ID in two spellings with different addresses.
    [{"id": "A", "email": "a@co.example", "full_name": "x"}, {"id": "a", "email": "b@co.example", "full_name": "x"}],
    [{"id": f"u{i}", "email": None, "full_name": "x"} for i in range(erpnext_users.MAX_DESCRIBED + 1)],
])
def test_users_not_in_their_shape_tell_no_one(users: Any) -> None:
    read = table({"users": users})
    assert read is None
    assert person("a", read) is None and person("a@co.example", read) is None


def test_one_id_in_two_spellings_with_one_address_is_one_user() -> None:
    users = table({"users": _users(("Ann@co.example", "ann@co.example"), ("ann@co.example", "ann@co.example"))})
    assert person("ANN@co.example", users) == "ann@co.example"


def test_an_address_without_an_at_is_no_address() -> None:
    users = table({"users": _users(("8c41f0a2d9", "not-an-address"))})
    assert person("8c41f0a2d9", users) is None
