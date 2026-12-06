"""The rules no Approvals level lifts, and no approved card either.

Approvals (``orchestrator.levels``) is the one check on what the Executive
does: under Hands-off a step runs, below it the step goes on an Approve
card. A few rules sit outside that choice, because they don't protect the
owner from their own Executive: they keep ERPNext's own rules, who is asking,
what an outside tool server may do, and what a day may cost. Each refuses
outright, at every level and inside an approved card, and each runs before
``levels.decide`` is asked.

They are listed here, by name, with where each is enforced, so a check that
refuses or holds outside ``levels`` can say which one it is. ``wired()``
resolves every entry, and the tests call it.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass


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
            "openexecutive.prompts.connected_systems.ERPNEXT_WITHHELD_AWAITING_PIN",
            "openexecutive.prompts.connected_systems.ERPNEXT_DRAFT_KINDS_AWAITING_PIN",
            "openexecutive.prompts.connected_systems.ERPNEXT_EVIDENCE_AWAITING_PIN",
            "openexecutive.orchestrator.erpnext_tool_pin.TOOL_DIGESTS",
        ),
        "An ERPNext tool or draft kind still waiting for its pin pair is refused, and a tool whose "
        "definition no longer matches its pinned digest is refused.",
    ),
    HardRule(
        "principal_only_tools",
        ("openexecutive.orchestrator.content_trust.PRINCIPAL_ONLY_TOOLS",),
        "load_mcp_server, saved tools, Python jobs and scripts are offered only while the principal "
        "speaks on a verified, interactive surface.",
    ),
    HardRule(
        "url_server_read_only",
        ("openexecutive.orchestrator.url_gate.check",),
        "A tool server reached over a URL runs only the tools listed for it by exact name (or approved "
        "on a runtime server's card for one conversation); every other tool of it is refused.",
    ),
    HardRule(
        "act_as_me_signed_send",
        ("openexecutive.delegation.verified.caller_refusal",),
        "Act as me sends as a person only for a signed caller who is that person.",
    ),
    HardRule(
        "delegation_daily_caps",
        (
            "openexecutive.delegation.caps.reserve",
            "openexecutive.delegation.handle_it.count_refusal",
            "openexecutive.delegation.workflow_email",
        ),
        "The per-person daily caps (DELEGATION_*_MAX_*) on drafts and on what is sent as a person.",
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
)

NAMES: frozenset[str] = frozenset(rule.name for rule in HARD_RULES)


def _resolve(path: str) -> object:
    try:
        return importlib.import_module(path)
    except ModuleNotFoundError:
        module, _, attribute = path.rpartition(".")
        return getattr(importlib.import_module(module), attribute)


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
