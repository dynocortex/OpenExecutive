"""ERPNext's chat tools, registered as an extension (orchestrator/extensions.py).

List this module in ``OPENEXECUTIVE_EXTENSIONS`` to offer them:

- ``propose_erpnext_draft`` (``integrations.erpnext_drafts``): an ERPNext draft
  left on a card the person approves. Asked on a turn with no verified caller
  too (``known_caller=False``), since ERPNext's panel names its user without
  OpenExecutive knowing who is speaking; ``erpnext_drafts.offered`` decides
  who may propose there, and a card asked for in the panel is only approved
  in the OpenExecutive app, signed in. Its dispatch row is private: it quotes
  the asker's own ERPNext view, as every ERPNext read does.
- ``propose_erpnext_rule`` (``integrations.erpnext_rules``): an approval
  limit in plain words, checked in the ERP as the person and left on a card
  whose tap proposes it there. Only on the person's own turn in this app's
  chat or a private message (never the panel or the desk:
  ``erpnext_rules.offered``), and only for a known caller. Its dispatch row
  is private.
- ``schedule_erp_metric`` and ``cancel_erp_metric`` (``briefing.erp_metrics``):
  the principal's scheduled ERP metrics, on their own chat turns.
- ``propose_promise`` and ``list_promises``
  (``integrations.erpnext_promise_cards``): a card to record what a customer
  or supplier promised, and the speaker's own promises. Offered where
  ERPNext answers the speaker as themselves in a conversation nobody else
  reads, the desk's Conversations included; both still run after a mail
  read (``delegation.lockdown.MAIL_TOUCHED_ALLOWED_TOOLS``). Their dispatch
  rows are private.
- ``who_decides_in_erp`` (``integrations.erpnext_who_decides``): who on the
  team may decide a kind of document, by ERPNext's own rules; offered only
  once that read is live (``ERPNEXT_ROLE_READS`` and its pin). Its dispatch
  row is private: its answer names people's ERPNext authority.

What each is offered on is its own ``offered``. As extension tools they are
never offered on an unattended run, a turn private to the principal, a turn
from another AI app or a replay, and Act as me's lockdown refuses them once
the turn has read the owner's mail.
"""
from __future__ import annotations

from openexecutive.briefing import erp_metrics
from openexecutive.integrations import (
    erpnext_drafts,
    erpnext_promise_cards,
    erpnext_rules,
    erpnext_who_decides,
)
from openexecutive.orchestrator.extensions import ExtraTool, register_tool


def who_decides_tool() -> ExtraTool:
    """``who_decides_in_erp`` as registered here (and by the eval runner for
    a scenario that stands in for its reads, ``evals.who_decides_stub``)."""
    return ExtraTool(
        definition=erpnext_who_decides.DEFINITION,
        handler=erpnext_who_decides.handle,
        offered=erpnext_who_decides.offered,
        private_row=True,
        read_only=True,
        activity_label="Checking who decides in the ERP…",
    )


def register() -> None:
    (propose,) = erpnext_drafts.draft_tools()
    register_tool(
        ExtraTool(
            definition=propose,
            handler=erpnext_drafts.handle_propose,
            offered=erpnext_drafts.offered,
            chip=erpnext_drafts.chip,
            known_caller=False,
            private_row=True,
            activity_label="Checking the draft with the ERP…",
        )
    )
    register_tool(
        ExtraTool(
            definition=erpnext_rules.tool_definition(),
            handler=erpnext_rules.handle_propose,
            offered=erpnext_rules.offered,
            chip=erpnext_rules.chip,
            private_row=True,
            activity_label="Checking the approval limit with the ERP…",
        )
    )
    register_tool(
        ExtraTool(
            definition=erpnext_promise_cards.LIST_TOOL,
            handler=erpnext_promise_cards.handle_list,
            offered=erpnext_promise_cards.offered,
            private_row=True,
        )
    )
    register_tool(
        ExtraTool(
            definition=erpnext_promise_cards.PROPOSE_TOOL,
            handler=erpnext_promise_cards.handle_propose,
            offered=erpnext_promise_cards.offered,
            chip=erpnext_promise_cards.chip,
            private_row=True,
        )
    )
    register_tool(who_decides_tool())
    for definition in erp_metrics.METRIC_TOOLS:
        register_tool(
            ExtraTool(
                definition=definition,
                handler=erp_metrics.METRIC_TOOL_HANDLERS[definition["name"]],
                offered=erp_metrics.offered,
            )
        )
