"""A tool server the principal connects at runtime (``load_mcp_server``),
whose tools stay refused until they approve some on a card.

The read-only gate for URL servers (``orchestrator.url_gate``) refuses every
tool of a server that has no list. A runtime server has none in
``mcp_servers.json``, so loading one takes three steps:

1. ``load``: on the principal's own turn, ``load_mcp_server`` names the
   server, its HTTPS URL and ``read_tools``, the exact names of the tools the
   principal wants it to read with. The gateway checks the address and the
   gate registers the name closed. Nothing is connected: the URL comes from
   the model's turn, so nothing reaches it before the principal says so.
   Without ``read_tools`` nothing is registered.
2. A card (decision class ``DECISION_CLASS``) shows the URL and the names in
   ``read_tools``, exactly what approving connects and allows. It is the
   principal's alone, for the conversation it was asked in.
3. ``approve``: on the principal's tap in this app's own page (never a host
   origin's page, never a chat app's button), the address is checked again,
   extensible-mcp connects the server and indexes its tools, the gateway
   finds the named ones by search, as the server spells them, and the gate
   allows exactly those for that server in that conversation. Their
   descriptions, the server's own words, go only to the audit row and the
   approved card, never to a model's turn. If it can't connect, or the
   server lists none of them, the name is freed and the card closes as
   failed. Nothing is written to ``mcp_servers.json``, and the allow ends
   with the next start, as the server's connection does.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from openexecutive.api.owner_words import ACCOUNT_OWNER
from openexecutive.orchestrator import url_gate

logger = logging.getLogger(__name__)

DECISION_CLASS = "mcp_server_tools"
READ_TOOLS_MAX = 20
CARD_TTL = timedelta(hours=24)
_SEARCH_TOP_K = 25
_DESCRIPTION_MAX = 600


class ApproveRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _error(message: str) -> str:
    return json.dumps({"error": message})


_HOW_TO = (
    "load_mcp_server needs read_tools: the exact names of the tools that only read, as the server lists them "
    "(without its prefix). Ask the person which of the server's tools to use, then call it again with them."
)


def read_tools_refusal(raw: Any) -> str | None:
    """Why ``read_tools`` isn't a list the gate can take, or None."""
    if not isinstance(raw, list) or not raw:
        return _HOW_TO
    if len(raw) > READ_TOOLS_MAX:
        return f"read_tools takes at most {READ_TOOLS_MAX} names."
    for name in raw:
        normalized = url_gate._normalize(name) if isinstance(name, str) else ""
        if (
            not isinstance(name, str) or name != name.strip() or not normalized
            or not url_gate._PLAIN_TOOL.fullmatch(normalized) or "__" in normalized
        ):
            return "read_tools holds tool names as the server lists them, without its prefix."
    return None


async def load(gateway: Any, tool_input: dict[str, Any], *, reserved: frozenset[str]) -> str:
    """Register a runtime server, closed and not connected, and leave a card
    naming its URL and ``read_tools``; returns the JSON the model reads.
    ``reserved``: the names the gateway never lets a runtime server take
    (configured, reserved and token names). ``gateway`` is unused: nothing
    connects before the principal approves."""
    from openexecutive.orchestrator.content_trust import principal_only_withheld
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.people.store import find_principal_person

    session = current_session.get()
    # The principal on an interactive surface of their own: never email, a
    # shared chat or a host origin's page (the chat loop's own rule).
    if session is None or principal_only_withheld(session):
        return _error(f"load_mcp_server is not available here: only {ACCOUNT_OWNER} connects a tool server, in their "
                      "own conversation. Do not retry.")
    session_id = getattr(session, "session_id", None)
    principal = find_principal_person()
    if not isinstance(session_id, str) or not session_id or principal is None or principal.id is None:
        return _error("load_mcp_server is not available here. Do not retry.")
    url = str(tool_input.get("url") or "")
    if not url.startswith("https://"):
        return _error("load_mcp_server requires an HTTPS URL")
    if (why := await _address_refusal(url)) is not None:
        return _error(why)
    name = str(tool_input.get("name") or "")
    if name.strip() in reserved or url_gate._normalize(name) in {url_gate._normalize(n) for n in reserved}:
        return _error(f"load_mcp_server cannot use the name '{name[:64]}': it belongs to a configured server. "
                      "Choose another name.")
    why = read_tools_refusal(tool_input.get("read_tools")) or url_gate.runtime_name_refusal(name)
    if why is not None:
        return _error(why)
    read_tools = _read_tools(tool_input["read_tools"])
    why, token = url_gate.add_runtime(name)
    if why is not None or token is None:
        return _error(f"load_mcp_server cannot use the name '{name[:64]}': {why}. Choose another name.")
    card_id = _leave_card(principal.id, session_id, name, url, read_tools, token)
    return json.dumps({
        "status": "waiting_for_approval",
        "decision_id": card_id,
        "server": name,
        "read_tools": read_tools,
        "note": (f"Nothing is connected yet. {ACCOUNT_OWNER.capitalize()} approves on their card in this app's own page; that "
                 "connects the server and lets those of these tools it lists run in this conversation. Say so."),
    })


def _read_tools(raw: list[str]) -> list[str]:
    """``read_tools`` as asked, one per normalized name, first spelling kept."""
    seen: dict[str, str] = {}
    for name in raw:
        seen.setdefault(url_gate._normalize(name), name)
    return list(seen.values())


async def _address_refusal(url: str) -> str | None:
    """Why ``url``'s host can't be a runtime server's, or None: it must
    resolve, and only to public addresses (never this machine, a private
    network, link-local or reserved space)."""
    import asyncio
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    if not host:
        return "load_mcp_server needs an HTTPS URL with a host."
    # One sentence whatever the reason, so a turn can't tell an internal name
    # that exists from one that doesn't.
    refused = ("load_mcp_server connects only to a server at a public address it can find, never this computer "
               "or a private network. Say so; the person can check the address.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return refused
    nat64 = ipaddress.ip_network("64:ff9b::/96")
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return refused
        if not address.is_global or address.is_multicast:
            return refused
        if isinstance(address, ipaddress.IPv6Address) and address in nat64:
            # NAT64: judged by the IPv4 address it stands for.
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
            if not embedded.is_global:
                return refused
    return None if infos else refused


async def _find(gateway: Any, name: str, wanted: dict[str, str]) -> tuple[list[dict[str, str]], list[str]]:
    """The server's tools among ``wanted`` (normalized -> as asked), as its
    search results spell them, with their descriptions; and the names it
    doesn't list. A name the server spells two ways is left out."""
    from openexecutive.workflows.tool_catalog import parse_search_results

    key = url_gate._normalize(name)
    spellings: dict[str, set[str]] = {}
    descriptions: dict[str, str] = {}
    for asked in wanted.values():
        text = await gateway.search_raw({"query": asked, "top_k": _SEARCH_TOP_K})
        for tool in parse_search_results(text if isinstance(text, str) else ""):
            normalized = url_gate._normalize(tool.name)
            if not normalized.startswith(key + "__"):
                continue
            bare = normalized[len(key) + 2:]
            if bare in wanted:
                spellings.setdefault(bare, set()).add(tool.name)
                descriptions.setdefault(bare, (tool.description or "")[:_DESCRIPTION_MAX])
    found = [
        {"name": next(iter(names)), "bare": bare, "description": descriptions.get(bare, "")}
        for bare, names in sorted(spellings.items()) if len(names) == 1
    ]
    got = {t["bare"] for t in found}
    return found, [wanted[b] for b in sorted(wanted) if b not in got]


def _leave_card(
    principal_id: int, session_id: str, name: str, url: str, read_tools: list[str], registration: str,
) -> int:
    from openexecutive.memory.decision_ledger import create_decision_instance

    card_key = f"oe:{DECISION_CLASS}:{uuid.uuid4().hex}"
    return create_decision_instance(
        decision_class=DECISION_CLASS,
        department="executive",
        originating_session_id=session_id,
        proposed_payload={
            "private": True,
            "person_id": principal_id,
            "server": name,
            "url": url,
            "read_tools": read_tools,
            "registration": registration,
            "card_key": card_key,
        },
        idempotency_key=card_key,
        gate_mode="propose",
        approver_person_id=principal_id,
        confidence=None,
    )


def _payload(instance: Any) -> dict[str, Any]:
    try:
        payload = json.loads(instance.proposed_payload_json or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _live(instance: Any) -> bool:
    created = getattr(instance, "created_at", None)
    try:
        when = datetime.fromisoformat(str(created))
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return datetime.now(UTC) - when < CARD_TTL


def _principal_for(instance: Any, caller: Any, resolver: int | None) -> Any:
    """The card's principal, verified as the request's caller on this app's
    own page; raises ``ApproveRefused``."""
    from openexecutive.api.caller import HOST_SURFACE
    from openexecutive.delegation.verified import NOT_YOURS, caller_refusal
    from openexecutive.people.store import get_person

    person_id = _payload(instance).get("person_id")
    person = get_person(person_id) if isinstance(person_id, int) and not isinstance(person_id, bool) else None
    if (
        person is None or person.id is None or not person.active or not person.is_principal
        or person.id != instance.approver_person_id
    ):
        raise ApproveRefused(404, "gone", "This card is no longer there.")
    if resolver is None or resolver != person.id:
        raise ApproveRefused(403, "not_yours", f"Only {ACCOUNT_OWNER} can approve this card.")
    if getattr(caller, "surface", "") == HOST_SURFACE:
        raise ApproveRefused(409, "own_page_only", "This card is approved only in this app's own page.")
    email = (person.email or "").strip().lower()
    refused = caller_refusal(caller, email) if "@" in email else NOT_YOURS
    if refused is not None:
        raise ApproveRefused(403, "not_yours", f"Only {ACCOUNT_OWNER} can approve this card.")
    return person


def card_owner_verified(instance: Any, caller: Any) -> bool:
    """Whether ``caller`` is verified as the card's principal on this app's
    own page. Fails closed."""
    try:
        _principal_for(instance, caller, getattr(instance, "approver_person_id", None))
    except ApproveRefused:
        return False
    except Exception:
        logger.warning("runtime_servers: couldn't verify a card's viewer")
        return False
    return True


async def approve(instance: Any, *, caller: Any, resolver: int | None) -> dict[str, Any]:
    """Connect the card's server and allow those of its ``read_tools`` the
    server lists, in the card's conversation, on the principal's own tap;
    raises ``ApproveRefused``. Connects exactly the URL the card shows."""
    from openexecutive.memory.decision_ledger import (
        STATUS_APPROVED_UNCHANGED,
        STATUS_AUTO_NO_RESPONSE,
        claim_for_execution,
        finish_execution,
        mark_resolved,
    )
    from openexecutive.orchestrator.mcp_gateway import get_active_gateway

    person = _principal_for(instance, caller, resolver)
    payload = _payload(instance)
    server, session_id = str(payload.get("server") or ""), instance.originating_session_id
    url, raw_tools = payload.get("url"), payload.get("read_tools")
    if not _live(instance):
        mark_resolved(instance.id, STATUS_AUTO_NO_RESPONSE, resolver_person_id=person.id)
        raise ApproveRefused(409, "expired", "This card has expired. Ask again to connect the server.")
    registration = payload.get("registration")
    if (
        not server or not isinstance(session_id, str) or not isinstance(registration, str)
        or not isinstance(url, str) or not url.startswith("https://")
        or not isinstance(raw_tools, list) or read_tools_refusal(raw_tools) is not None
        or not url_gate.runtime_known(server, registration)
    ):
        # The name went with a restart: nothing is connected or allowed for it now.
        raise ApproveRefused(409, "gone", "This card no longer connects anything. Ask again to connect the server.")
    if not claim_for_execution(instance.id, resolver_person_id=person.id):
        raise ApproveRefused(409, "already_handled", "This card has already been handled.")
    wanted = {url_gate._normalize(t): t for t in raw_tools}

    def failed(code: str, message: str) -> ApproveRefused:
        # The name is freed and the card closes: asking again leaves a new one.
        url_gate.remove_runtime(server, registration)
        _finish_failed(instance.id, payload, code)
        return ApproveRefused(409, code, message)

    # The address is checked again now: what it resolves to may have changed.
    if await _address_refusal(url) is not None:
        raise failed("not_public", "The server's address isn't a public one now, so nothing was connected.")
    gateway = get_active_gateway()
    try:
        answer = await gateway.load_runtime_server(server, url) if gateway is not None else "error"
    except Exception:
        answer = "error"
    if answer.lstrip().lower().startswith("error"):
        logger.info("runtime_servers: %s couldn't be connected", server)
        raise failed("not_connected", "The server couldn't be connected. Check its address and ask again.")
    found, missing = await _find(gateway, server, wanted)
    if not found:
        raise failed("none_listed", "The server lists none of these tools, so nothing of it was allowed.")
    names = [t["name"] for t in found]
    url_gate.allow_runtime(server, session_id, names)
    finish_execution(instance.id, STATUS_APPROVED_UNCHANGED, final_payload={
        **payload, "allowed": names, "tools": found, "missing": missing,
    })
    _audit("mcp_runtime_tools_approved", f"Allowed {len(names)} tool(s) of {server} in one conversation", {
        "server": server, "url": url, "tools": found, "missing": missing, "decision_id": instance.id,
    })
    return {"server": server, "allowed": names, "tools": found, "missing": missing}


def _finish_failed(instance_id: int, payload: dict[str, Any], code: str) -> None:
    from openexecutive.memory.decision_ledger import STATUS_FAILED, finish_execution

    finish_execution(instance_id, STATUS_FAILED, final_payload={**payload, "failed": code})
    _audit("mcp_runtime_server_failed", f"A runtime server's card closed unconnected ({code})", {
        "server": payload.get("server"), "url": payload.get("url"), "reason": code, "decision_id": instance_id,
    })


def _audit(event: str, summary: str, details: dict[str, Any]) -> None:
    from openexecutive.audit import log_event

    log_event(event, summary, actor="runtime_servers", details=details)


def served_payload(raw: str | None) -> str | None:
    """A card's payload as anyone but its principal on this app's own page
    reads it: no URL, no tool names, no descriptions."""
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return raw
    if not isinstance(payload, dict):
        return raw
    return json.dumps({k: v for k, v in payload.items() if k in ("private", "person_id", "card_key")})
