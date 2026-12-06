"""The rules no Approvals level lifts, and no approved card either.

Approvals (``orchestrator.levels``) is the one check on what the Executive
does: under Hands-off a step runs, below it the step goes on an Approve
card. A few rules sit outside that choice, because they don't protect the
owner from their own Executive: they keep ERPNext's own rules, who is asking,
what an outside tool server may do, who a turn speaks for, and what a day may
cost. Each holds at every level and inside a step the owner approved
(``levels.approved``). They are enforced where the call is carried out, not
before the level is asked: a step may still be put on an Approve card and
then be refused when it runs.

They are listed here by name, with the code that enforces each, so a check
that refuses or holds outside ``levels`` can say which one it is.
``wired()`` resolves every entry; the tests call it and drive the ERP rules
under Hands-off and inside an approved card.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from types import ModuleType


@dataclass(frozen=True)
class HardRule:
    name: str
    # Dotted paths (module, then attribute) to what enforces it.
    where: tuple[str, ...]
    what: str


HARD_RULES: tuple[HardRule, ...] = (
    HardRule(
        "erpnext_signed_caller",
        ("openexecutive.orchestrator.mcp_gateway._check_erpnext_caller",),
        "Every erpnext__* call carries the signed caller of the person asking, minted per call; "
        "an asker who can't be signed for never reaches ERPNext.",
    ),
    HardRule(
        "erpnext_draft_path",
        (
            "openexecutive.orchestrator.mcp_gateway._check_erpnext_draft",
            "openexecutive.orchestrator.erpnext_caller.draft_call_for",
        ),
        "An erpnext__draft* call runs only inside the draft path's own marker for exactly that tool "
        "and those arguments: a draft card, its check or its approver's run.",
    ),
    HardRule(
        "erpnext_signed_purpose",
        (
            "openexecutive.orchestrator.mcp_gateway._check_rule_call",
            "openexecutive.orchestrator.mcp_gateway._check_export_call",
            "openexecutive.orchestrator.mcp_gateway._check_erpnext_proposal",
            "openexecutive.orchestrator.erpnext_caller.other_marker_bound",
        ),
        "The signed-purpose markers (rule_check_run, rule_card_run, export_run) each cover their "
        "own call, and are refused beside any other marker.",
    ),
    HardRule(
        "erpnext_awaiting_pin",
        (
            "openexecutive.orchestrator.mcp_gateway.MCPGateway.call_tool",
            "openexecutive.prompts.connected_systems.ERPNEXT_WITHHELD_AWAITING_PIN",
            "openexecutive.prompts.connected_systems.ERPNEXT_DRAFT_KINDS_AWAITING_PIN",
            "openexecutive.orchestrator.erpnext_tool_pin.TOOL_DIGESTS",
        ),
        "MCPGateway.call_tool refuses an ERPNext tool or draft kind still waiting for its pin pair, "
        "and a tool whose definition no longer matches its pinned digest.",
    ),
    HardRule(
        "principal_only_tools",
        (
            "openexecutive.orchestrator.content_trust.principal_only_withheld",
            "openexecutive.orchestrator.content_trust.PRINCIPAL_ONLY_TOOLS",
        ),
        "load_mcp_server, saved tools, Python jobs and scripts are offered only while the principal "
        "speaks on an interactive, verified surface, never by mail. One the model emits anyway "
        "never runs on its own: at most it is the owner's Approve card.",
    ),
    HardRule(
        "url_server_read_only",
        ("openexecutive.orchestrator.url_gate.check",),
        "A tool server reached over a URL runs only the tools listed for it by exact name (or approved "
        "on a runtime server's card for one conversation); every other tool of it is refused.",
    ),
    HardRule(
        "not_the_owner_runs_at_balanced",
        (
            "openexecutive.orchestrator.outside_mode._someone_else",
            "openexecutive.orchestrator.levels.decide",
        ),
        "For what a chat, mail or app turn asks and what the gate, departments and action cards decide: "
        "Hands-off is the owner's own. A turn whose words may be someone else's (a teammate, a "
        "stranger's mail, another AI app not signed in as the owner, a host page, a shared chat) and "
        "an unattended run never reach it, and an unattended run's sends and writes are a card at "
        "every level. Handle it for me's inbox watcher, which sends as each person under their own "
        "switch, reads the company's level and is not covered here.",
    ),
    HardRule(
        "act_as_me_signed_send",
        (
            "openexecutive.delegation.verified.caller_refusal",
            "openexecutive.delegation.handle_it.signing_ok",
        ),
        "A tap that sends as a person needs a signed caller who is that person; what goes on its own "
        "as someone goes only with signed callers configured, or on local login, where the one person "
        "at the machine is the owner.",
    ),
    HardRule(
        "delegation_daily_caps",
        (
            "openexecutive.delegation.caps.reserve",
            "openexecutive.delegation.handle_it.count_refusal",
            "openexecutive.delegation.workflow_email._send_slot",
            "openexecutive.delegation.action_cards.ON_ITS_OWN_PER_DAY",
        ),
        "The per-person daily caps (DELEGATION_*_MAX_*, and the actions carried out on their own a "
        "day) on drafts and on what is sent as a person.",
    ),
    HardRule(
        "server_side_fetch",
        (
            "openexecutive.orchestrator.mcp_gateway._check_url_fetch",
            "openexecutive.orchestrator.mcp_gateway._check_attachment_urls",
        ),
        "A tool that fetches a URL on the server, or mails an attachment from one, is refused at "
        "every level: no card makes carrying data out that way safe.",
    ),
    HardRule(
        "demo_person_reads_only",
        ("openexecutive.people.demo.demo_turn", "openexecutive.people.demo.demo_refusal"),
        "A demo person's turn reads and answers only; anything else is refused, never carded.",
    ),
)

NAMES: frozenset[str] = frozenset(rule.name for rule in HARD_RULES)


def _resolve(path: str) -> object:
    """The attribute ``path`` names (``module.attr`` or ``module.Class.attr``);
    never a bare module, which would always resolve."""
    parts = path.split(".")
    for split in range(len(parts) - 1, 0, -1):
        try:
            found: object = importlib.import_module(".".join(parts[:split]))
        except ModuleNotFoundError:
            continue
        for name in parts[split:]:
            found = getattr(found, name)
        if isinstance(found, ModuleType):
            # A module names no rule: it would always resolve.
            raise ImportError(path)
        return found
    raise ImportError(path)


def wired() -> list[str]:
    """Every ``where`` that no longer resolves, as ``name: path``; empty when
    each rule still names code that exists."""
    missing: list[str] = []
    for rule in HARD_RULES:
        for path in rule.where:
            try:
                _resolve(path)
            except (ImportError, AttributeError):
                missing.append(f"{rule.name}: {path}")
    return missing
