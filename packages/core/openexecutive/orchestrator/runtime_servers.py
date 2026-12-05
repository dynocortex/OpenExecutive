"""A tool server the principal connects at runtime (``load_mcp_server``),
whose tools stay refused until they approve some on a card.

The read-only gate for URL servers (``orchestrator.url_gate``) refuses every
tool of a server that has no list. A runtime server has none in
``mcp_servers.json``, so loading one takes three steps:

1. ``load``: on the principal's own turn, ``load_mcp_server`` names the
   server, its HTTPS URL and ``read_tools``, the exact names of the tools the
   principal wants it to read with. The gate registers the server closed,
   extensible-mcp connects it and indexes its tools, and the gateway finds
   the named ones by search, as the server spells them. Without
   ``read_tools`` nothing is connected.
2. A card (decision class ``DECISION_CLASS``) lists the tools found, each
   with its description shown as the server's own words. It is the
   principal's alone, for the conversation it was asked in.
3. ``approve``: on the principal's tap in this app's own page (never a host
   origin's page, never a chat app's button), the gate allows exactly those
   names for that server in that conversation. Nothing is written to
   ``mcp_servers.json``, and the allow ends with the next start, as the
   server's connection does.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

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
    """Connect a runtime server and leave a card listing the tools found
    among ``read_tools``; returns the JSON the model reads. ``reserved``: the
    names the gateway never lets a runtime server take (configured, reserved
    and token names)."""
    from openexecutive.orchestrator.content_trust import principal_only_withheld
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.people.store import find_principal_person

    session = current_session.get()
    # The principal on an interactive surface of their own: never email, a
    # shared chat or a host origin's page (the chat loop's own rule).
    if session is None or principal_only_withheld(session):
        return _error("load_mcp_server is not available here: only the principal connects a tool server, in their "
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
    wanted = {url_gate._normalize(t): t for t in tool_input["read_tools"]}
    why, token = url_gate.add_runtime(name)
    if why is not None or token is None:
        return _error(f"load_mcp_server cannot use the name '{name[:64]}': {why}. Choose another name.")
    try:
        answer = await gateway.load_runtime_server(name, url)
    except Exception:
        answer = "error"
    if answer.lstrip().lower().startswith("error"):
        # The server's own words never reach the model: they're outside text.
        url_gate.remove_runtime(name, token)
        logger.info("runtime_servers: %s couldn't be connected", name)
        return _error("The server couldn't be connected. Say so; the person can check its address and try again.")
    found, missing = await _find(gateway, name, wanted)
    if not found:
        return _error("The server is connected, but it lists none of the tools named in read_tools, so nothing of "
                      "it can be used. Say so, with the names that were asked for.")
    card_id = _leave_card(principal.id, session_id, name, url, found, missing, token)
    return json.dumps({
        "status": "waiting_for_approval",
        "decision_id": card_id,
        "server": name,
        "tools": [t["bare"] for t in found],
        "missing": missing,
        "note": ("The principal approves these tools on their card in this app's own page; until then none of "
                 "them runs. Say so, and name any of read_tools the server doesn't list."),
    })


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
    principal_id: int, session_id: str, name: str, url: str, found: list[dict[str, str]], missing: list[str],
    registration: str,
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
            "tools": found,
            "missing": missing,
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
        raise ApproveRefused(403, "not_yours", "Only the principal can approve this card.")
    if getattr(caller, "surface", "") == HOST_SURFACE:
        raise ApproveRefused(409, "own_page_only", "This card is approved only in this app's own page.")
    email = (person.email or "").strip().lower()
    refused = caller_refusal(caller, email) if "@" in email else NOT_YOURS
    if refused is not None:
        raise ApproveRefused(403, "not_yours", "Only the principal can approve this card.")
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


def approve(instance: Any, *, caller: Any, resolver: int | None) -> dict[str, Any]:
    """Allow the card's tools for its server in its conversation, on the
    principal's own tap; raises ``ApproveRefused``."""
    from openexecutive.audit import log_event
    from openexecutive.memory.decision_ledger import (
        STATUS_APPROVED_UNCHANGED,
        STATUS_AUTO_NO_RESPONSE,
        claim_for_execution,
        finish_execution,
        mark_resolved,
    )

    person = _principal_for(instance, caller, resolver)
    payload = _payload(instance)
    server, session_id = str(payload.get("server") or ""), instance.originating_session_id
    tools = [t for t in payload.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str)]
    if not _live(instance):
        mark_resolved(instance.id, STATUS_AUTO_NO_RESPONSE, resolver_person_id=person.id)
        raise ApproveRefused(409, "expired", "This card has expired. Ask again to connect the server.")
    registration = payload.get("registration")
    if (
        not server or not tools or not isinstance(session_id, str) or not isinstance(registration, str)
        or not url_gate.runtime_known(server, registration)
    ):
        # The server went with a restart: nothing is allowed for it now.
        raise ApproveRefused(409, "gone", "The server isn't connected any more. Ask again to connect it.")
    if not claim_for_execution(instance.id, resolver_person_id=person.id):
        raise ApproveRefused(409, "already_handled", "This card has already been handled.")
    names = [t["name"] for t in tools]
    url_gate.allow_runtime(server, session_id, names)
    finish_execution(instance.id, STATUS_APPROVED_UNCHANGED, final_payload={**payload, "allowed": names})
    log_event(
        "mcp_runtime_tools_approved",
        f"Allowed {len(names)} tool(s) of {server} in one conversation",
        actor="runtime_servers",
        details={"server": server, "tools": names, "decision_id": instance.id},
    )
    return {"server": server, "allowed": names}


def served_payload(raw: str | None) -> str | None:
    """A card's payload as anyone but its principal on this app's own page
    reads it: no URL, no tools, no descriptions."""
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return raw
    if not isinstance(payload, dict):
        return raw
    return json.dumps({k: v for k, v in payload.items() if k in ("private", "person_id", "card_key")})
