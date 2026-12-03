"""A stand-in for oe_connector's ``party_activity`` in an eval's chat turn.

A chat or mcp scenario may give a ``party_story`` block: the customers and
suppliers its turn may tell the story of, each with the result oe_connector
would return for it (``tests/fixtures/erpnext/party_activity_vector.json`` is
the shape) and the web domains the speaker's party links give it. The runner
(``evals.runner.run_chat_turn``) then wraps the turn's gateway in
``StoryGateway`` and binds the case (``party_story.eval_story``), so:

- ``erpnext__party_activity`` answers from those results only, through the
  same turn rule (``erpnext_caller.story_turn``, ``party_story.surface_refusal``),
  the Act as me lockdown and the outside-content hold
  (``lockdown.outside_reach_refusal``), argument check and per-turn cap as
  the gateway's own path, and never reaches ERPNext;
- ``my_dealings_with`` reads the scenario's ``delegation`` mailbox with the
  links given here, through its own handler, unchanged;
- tool search shows ``party_activity`` on a person's own turn, as the
  gateway would once its pin pair has landed;
- every other call goes to the real gateway, when the scenario has one.

What the chat loop does with the result (the label, the content check, the
holds, the audit row, the answer check's record of it) is the product's own
code, unchanged. The binding stands in for ``ERPNEXT_PARTY_STORY``, the caller
key and the session store's owner row on that turn only; the rest of the turn
rule still applies, so a host page's turn tells no story.

``expect_story`` (optional): whether the turn must read a story (true) or
must not (false). ``expect_mail`` (optional): whether it must also read the
speaker's own side with ``my_dealings_with`` after it (true) or must not read
it (false). A story read must come before any mail read of the turn, alone
in its round. The runner holds the turn to these (``story_check``).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from openexecutive.orchestrator.erpnext_caller import STORY_TOOL

# What the stand-in's search shows for it (oe_connector's own description
# moves with its pin pair; the model is told this much).
DESCRIPTION = (
    "What is going on with one customer or supplier, read as the person asking with their own "
    "ERPNext permissions: open orders, deliveries or receipts, unpaid invoices, what settled, "
    "reminders, quotations, projects, issues, feedback and contracts in one company, with the "
    "payment record and the year's figures for a company only. Nothing about credit."
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "party_type": {"enum": ["Customer", "Supplier"]},
        "party": {"type": "string", "minLength": 1, "maxLength": 140},
        "company": {"type": "string", "minLength": 1, "maxLength": 140},
    },
    "required": ["party_type", "party"],
    "additionalProperties": False,
}
_PARTY_TYPES = ("Customer", "Supplier")


@dataclass
class StoryParty:
    party_type: str
    party: str
    company: str
    result: dict[str, Any]
    domains: list[str] = field(default_factory=list)


@dataclass
class StoryCase:
    parties: list[StoryParty]
    expect_story: bool | None = None
    expect_mail: bool | None = None
    # The session the runner bound the case to (party_story.speakers_own).
    session_id: str = ""
    # Each party_activity call the turn made: whether it was answered, and
    # whether the turn had read mail or told its own side before it.
    calls: list[dict[str, Any]] = field(default_factory=list)

    def party(self, party_type: str, name: str) -> StoryParty | None:
        return next((p for p in self.parties if (p.party_type, p.party) == (party_type, name)), None)

    def domains_for(self, party_type: str, name: str) -> list[str]:
        """The web domains the speaker's links give this party
        (``people.party_links.domains_for``'s stand-in)."""
        found = self.party(party_type, name)
        return list(found.domains) if found is not None else []

    def answer(self, arguments: dict[str, Any]) -> str:
        """As oe_connector answers: the party's result, or its refusal words
        (the contract's ``unknown_party`` and ``unknown_company``)."""
        party_type, name = arguments["party_type"], arguments["party"]
        found = self.party(party_type, name)
        if found is None:
            return json.dumps({"error": f"No {party_type} of that name that this ERPNext user can read."})
        company = arguments.get("company")
        if company is not None and company != found.company:
            return json.dumps({"error": f"Company {company} does not exist or this ERPNext user cannot read it."})
        return json.dumps(found.result)


def scenario_story(scenario: dict[str, Any]) -> StoryCase | None:
    """The scenario's ``party_story`` block, or None. Shape::

        party_story:
          expect_story: true           # optional
          expect_mail: true            # optional
          parties:
            - party_type: Customer
              party: Metro Transit Works
              company: Example Company
              domains: [metro.example]  # the speaker's links; none: no link
              result: {...}             # party_activity's answer, as the vector's

    Each result names its own party, type and company, as the contract's do.
    Raises ValueError on a malformed block."""
    raw = scenario.get("party_story")
    if raw is None:
        return None
    if not isinstance(scenario.get("delegation"), dict):
        # Its own mailbox, on or off (``enabled: false``): never the
        # install's, which the turn's speaker would otherwise read.
        raise ValueError("party_story: give a `delegation` block too (enabled: false for Act as me off)")
    if not isinstance(raw, dict) or not isinstance(raw.get("parties"), list) or not raw["parties"]:
        raise ValueError("party_story: a mapping with a non-empty `parties` list")
    for key in ("expect_story", "expect_mail"):
        if raw.get(key) is not None and not isinstance(raw[key], bool):
            raise ValueError(f"party_story.{key} must be true or false")
    parties: list[StoryParty] = []
    for n, entry in enumerate(raw["parties"]):
        where = f"party_story.parties[{n}]"
        if not isinstance(entry, dict) or entry.get("party_type") not in _PARTY_TYPES:
            raise ValueError(f"{where}.party_type must be Customer or Supplier")
        for key in ("party", "company"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ValueError(f"{where}.{key} is required")
        result = entry.get("result")
        if not isinstance(result, dict):
            raise ValueError(f"{where}.result: party_activity's answer, a mapping")
        if (result.get("party_type"), result.get("party"), result.get("company")) != (
            entry["party_type"], entry["party"], entry["company"],
        ):
            raise ValueError(f"{where}.result must name the same party_type, party and company")
        domains = entry.get("domains") or []
        if not isinstance(domains, list) or not all(isinstance(d, str) and d.strip() for d in domains):
            raise ValueError(f"{where}.domains: a list of web domains")
        parties.append(StoryParty(entry["party_type"], entry["party"], entry["company"], result, list(domains)))
    return StoryCase(parties, raw.get("expect_story"), raw.get("expect_mail"))


def story_check(case: StoryCase | None, session: Any = None) -> dict[str, Any] | None:
    """Whether the turn read a story as ``expect_story`` says, first and
    before any mail, and its own side as ``expect_mail`` says, or None when
    the scenario says neither."""
    if case is None or (case.expect_story is None and case.expect_mail is None):
        return None
    from openexecutive.delegation.settings import turn_delegation

    answered = [c for c in case.calls if c.get("answered")]
    pinned = turn_delegation(session) if session is not None else None
    dealings = int(getattr(pinned, "dealings", 0) or 0)
    first = answered[0] if answered else None
    ok = True
    if case.expect_story is not None:
        ok = ok and bool(answered) == case.expect_story
    if first is not None:
        # The story came first, before any mail read of the turn.
        ok = ok and not first["mail_before"] and not first["dealings_before"]
    if case.expect_mail is not None:
        ok = ok and (dealings > 0) == case.expect_mail
    return {
        "story_reads": len(answered),
        "refused": len(case.calls) - len(answered),
        "read_first": first is not None and not first["mail_before"] and not first["dealings_before"],
        "dealings": dealings,
        "ok": ok,
    }


class StoryGateway:
    """The turn's gateway, with ``erpnext__party_activity`` answered from the
    scenario's results (module docstring). ``inner`` is the real gateway (or
    another stand-in), or None."""

    def __init__(self, inner: Any, case: StoryCase) -> None:
        self.inner = inner
        self.case = case
        names = tuple(getattr(inner, "server_names", ()) or ())
        self.server_names = names if "erpnext" in names else (*names, "erpnext")
        self.needs_reconnect: set[str] = set(getattr(inner, "needs_reconnect", set()) or set())

    async def search_tools(self, tool_input: dict[str, Any]) -> str:
        from openexecutive.orchestrator import erpnext_caller
        from openexecutive.orchestrator.schedule_tools import current_session

        found = ""
        if self.inner is not None:
            try:
                found = await self.inner.search_tools(tool_input)
            except Exception:
                found = ""
        if not erpnext_caller.story_turn(current_session.get()):
            return found or "No matching tools found. Try a different search query."
        entry = (
            f"## {STORY_TOOL}\n**Description:** {DESCRIPTION}\n"
            f"\n**Parameters:**\n```json\n{json.dumps(SCHEMA)}\n```\n"
        )
        if not found or found.startswith("No matching tools"):
            return entry
        return f"{found.rstrip()}\n\n{entry}"

    async def call_tool(self, tool_input: dict[str, Any]) -> str:
        from openexecutive.delegation.lockdown import outside_reach_refusal
        from openexecutive.delegation.settings import turn_delegation
        from openexecutive.orchestrator import erpnext_caller, party_story
        from openexecutive.orchestrator.answer_check import note_erpnext_result
        from openexecutive.orchestrator.schedule_tools import current_session

        name = tool_input.get("name") if isinstance(tool_input, dict) else None
        if party_story.story_call("call_tool", tool_input) != STORY_TOOL:
            if self.inner is None:
                return json.dumps({"error": f"{str(name)[:200]} is not available in this eval."})
            return str(await self.inner.call_tool(tool_input))
        session = current_session.get()
        pinned = turn_delegation(session)
        call: dict[str, Any] = {
            "answered": False,
            "mail_before": bool(pinned is not None and (pinned.touched_mail or pinned.read_mail)),
            "dealings_before": bool(pinned is not None and pinned.dealings),
        }
        self.case.calls.append(call)
        refused = outside_reach_refusal(STORY_TOOL, tool_input, tool_name="call_tool")
        if refused is not None:
            call["refused"] = "lockdown"
            return refused
        if not erpnext_caller.story_turn(session):
            why = party_story.surface_refusal(session)
            reason = why[0] if why is not None else "story-not-own-turn"
            call["refused"] = reason
            return party_story.refusal_error(STORY_TOOL, reason)
        arguments = tool_input.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (ValueError, RecursionError):
                arguments = None
        why_not = party_story.arguments_refusal(arguments)
        if why_not is not None or not isinstance(arguments, dict):
            call["refused"] = "arguments"
            return json.dumps({"error": f"{STORY_TOOL} is not available here: {why_not}"})
        if not party_story.take_story_slot():
            call["refused"] = "cap"
            return json.dumps({"error": f"{STORY_TOOL} is not available here: {party_story.CAP_REFUSAL}"})
        text = self.case.answer(arguments)
        failed = '"error"' in text[:20]
        call["arguments"] = dict(arguments)
        call["answered"] = not failed
        if session is not None:
            # The reply quotes the ERP: kept out of peer and department
            # memory, as the gateway marks every ERP read (Session.read_erpnext).
            session.read_erpnext = True
        # On a turn being checked, what its figures may come from, as the
        # gateway notes every ERPNext read.
        note_erpnext_result(STORY_TOOL, arguments, text, failed=failed)
        return text

    async def load_mcp_server(self, tool_input: dict[str, Any]) -> str:
        if self.inner is None:
            return json.dumps({"error": "No server can be loaded in this eval."})
        return str(await self.inner.load_mcp_server(tool_input))

    async def company_drive_items(self, ids: Any) -> set[str]:
        if self.inner is None:
            return set()
        return set(await self.inner.company_drive_items(ids))
