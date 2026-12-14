"""The pinned digests of oe_connector's tool definitions.

Design "Next", item 5 (oe_connector's ``docs/erpnext-integration.md``). What
the model is told an ``erpnext__*`` tool does is its description and input
schema as ``search_tools`` returns them, straight from oe_connector. Someone
who can change the app on the bench could change what a tool claims to do, or
add an instruction to a description, with no visible sign. So this install
pins each tool's digest, and the gateway drops at discovery any ``erpnext__*``
tool whose definition doesn't match (``mcp_gateway``): it is never shown, and
a call to it is refused.

**The digest** is oe_connector's ``protocol.definition_digest``: SHA-256 of
``{name, description, inputSchema}`` as ``tools/list`` serves them, spelled as
``erpnext_caller.canonical_json`` (sorted keys, no spaces, UTF-8); ``name`` is
oe_connector's own (``run_report``, not ``erpnext__run_report``). The title
and annotations are left out. ``tools_digest`` over every pin is oe_connector's
``TOOLS_DIGEST``; the tests check both against its vector.

**Changing a tool.** A release of oe_connector that changes a definition
updates its ``TOOLS_DIGEST`` and this pin in the same pair of PRs; ``bench
oe-connector-tool-digests`` prints both. Until then the changed tool is
dropped here, and the gateway's log says which and why.
"""
from __future__ import annotations

import hashlib
from typing import Any

from openexecutive.orchestrator.erpnext_caller import canonical_json

ERPNEXT_PREFIX = "erpnext__"

# `bench oe-connector-tool-digests`, oe_connector at TOOLS_DIGEST below.
TOOL_DIGESTS: dict[str, str] = {
    "answer_check_context": "e47289b5bb6c6d13adf87286a8faacb55014aaca18b752ae25a424f482db59b6",
    "approvals_waiting": "b4e71a0a8d94f6c501ec0828a57703aa09c1c4c12d8dcababde5b2b73bafe2ff",
    "audit_drafts": "086c6aaa377a06f3104d176d57cd9201ff14ab9e0f510a059e373df67d992149",
    "bank_line_candidates": "310b32757b2b53c3c2cd0603b16f7cbd719e01ed41f17d0c213bb033ccd42e74",
    "bank_lines_to_match": "f6d693c3f0bfc4bdd16e8ab2192aa1473ca02181cf98c94da09c5f65e3cbe609",
    "bank_rule_evidence": "6f4ad32a5c88e39e360cade4c848bc4ed180cb4b4f2f4b0e77c6d80c8377828b",
    "check_readers": "7a70c76709317e4715843736fb7119e4baef690ad8ce16c648b13abdf7a1d7e6",
    "confirm_figure": "3680631db90ef5811ffeae4883eeb8ff5fad7af48d3a1b18731045ead70cbcd3",
    "customer_payment_record": "bc44bdf75584cddd694be2ed385c750e0295075270789af7cd8cf7d8191849aa",
    "describe_doctype": "857eb11de056c01ca1a85be1552e22e04068b63bf37ccdf7de15edfc99cc13a3",
    "describe_report": "702e1c25ef62f819c2efe0421270b83779f882ae709067cc2189696e32ff4f7c",
    "draft_block_invoice": "b113e010bf1f00ad219163c09ba9c5a8dfff10c94acb10998642998048c5d8cf",
    "draft_check": "906f5fd956be2bc7a1e9b84697bb6fafc542b94d955b4ab4a3829f79d42781f6",
    "draft_comment": "7990cbcbade4a1aee9d8e8afab2a91df82d9d700fcbf109389758053af5b43b5",
    "draft_credit_note": "4f1259b76a6d1c88cf8432c1d330e175c268ce1671b696fee2a5436b111b696e",
    "draft_dispute": "d5bef07d5fb3b0728245cb277aef4fef65eece0ca3a08b3494b0cca66f5278e5",
    "draft_dunning": "e02463385959089f32f6d145348e87b69b1e67e4e72b1eaf4f30e689e005c45c",
    "draft_fill_purchase_invoice": "cf8f9f10e1c780e1a13f7672f21aab1b671f22ea3842200e34ff1b6ddc2544c5",
    "draft_match_bank_line": "4657fa557418a13578a68fc6237eea550dc61adb0c7451cb6b8f500bc0a838e5",
    "draft_material_request": "4397bbc6bef11249ee0943c62cb354f536cef005e4438597c5742a405538ca4d",
    "draft_purchase_order": "e184ec2763b3c2de7bda7851ec656519943f9162bfa181769e1c440e9043b53e",
    "draft_quotation": "9418aa69f719a5399d7c714fa338f579851b882364f321f344c7369793b08bbf",
    "draft_return_delivery": "1ddb6654acaae2b07ca9d6943aecde2edef9b2cc758b12ef74722d2a9d4cb701",
    "draft_stock_transfer": "bf965d56a70bb804bc657d4e2fbcdd4bf520af2640e9cef201ce127325de3230",
    "draft_todo": "b58accc1a3c980babf5fbc08c0696bcbdb590618287e2e85528a45554994106b",
    "draft_update": "e1508efc4843b8d36ea5f2fb45c5e8c2ddc337bb3dcd470fa93485f333ce2b9f",
    "export_rows": "8d9d6387329d9427bae78f4e2d49a79dea1f005035082ed2a77eaefca109bca1",
    "find_parties": "9024f1f1aa8a965a7a0ca526886d28213ed38208432e9fc8031ad27ef4ad817d",
    "get_record": "4d486bf8e9cc6afce155b722b3565f4908563b4580838722a3ee7d28841c3698",
    "list_records": "11b5293628e6c26937a4b8c568231f1bec8e41b977de0a05675fa492aa34f387",
    "mail_invoices_to_fill": "99c8085c2e698b8c927aa148155e99eb0a5dac03f1ecd0b3920c8dc5b00196f7",
    "may_decide": "49476cd75bcdfc5cdbef1ec56403e7b52ce19d1c524f6e412902ae09df84489c",
    "party_activity": "0406fc848c371e5228a318c959fa57471ad96f5c7ba33bd1bbd5bd44b4eb3283",
    "party_brief": "5b1bd79a3d896338ab565cfff2cc31a71ddbddcae02149311134408a81b9ecf5",
    "party_domains": "07b6f40adea43053c9e3f18d36e085c8e231ce021fa44c524945ef5f1b823104",
    "propose_approval_rule": "3ac60c9dd1ec371889fc0d7060f8c921b8e73484c9a1f5429a3dceaedbede0d4",
    "propose_rule": "8fd8fa429b8fcf10ff53fd2ecd93cf9b8a1a4db91b12e649ec0590c2bb09b3a0",
    "proposed_rules": "049ba1c46f1bc9bb431c4e7b1e66dc22daf34b55102a876fa6af7d4a2950373b",
    "read_attachment": "e16a1b230d4965dc7c3c3fec868b2259706705c3e52d8354e1afeb5e26e6c2a1",
    "rule_check": "58a24dd36d9807e716451fc4aeb766fb84f19388f9815593504db922143d4a47",
    "run_report": "b4d391a1a2c9a66de10c3ccaf494d6006a82c3fb4311b38a0585196675bba387",
    "search_catalog": "dbe9c1e72588824ebed3dcbfc01e0d90b39d4ad82ab0168d9cc6c0756b0f137c",
    "show_in_erpnext": "dff36d8d7403b07ceeef7e195ef117c5dee9f5adf8a42467418e5738a0d696d6",
    "supplier_bank_changed": "5cbdd446fb7c1b3da9fed53cc0a23930e019a5a6cbc9ad175bba6e9c8355f505",
    "supplier_invoices": "f11300d594d4c9dd89e0f02e6fc23e1bda522fef3259ba3fb62321b5b83b0875",
    "supplier_order": "e4f891661b8fad016d322c8dead3f550affb761cfb8555ede7a77b316be61970",
    "supplier_orders": "abfa94e11de532f9cf1531c221dd4f8e8120816c215fb4b2780fd2edc338c1f8",
}
# oe_connector's protocol.TOOLS_DIGEST for the definitions pinned above.
TOOLS_DIGEST = "facf494d025aabac2e52bdbdd19ce5a8352898c97f5e492b628bdd867eb0851e"

# The supplier tools as oe_connector serves them (its mcp/protocol.py
# SUPPLIER_TOOLS), offered to the A2A agent from this copy rather than from
# what the server sends; a test holds each to its digest above.
_SUPPLIER_LIMIT = {"type": "integer", "minimum": 1, "maximum": 100}
SUPPLIER_TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "supplier_invoices",
        "description": "For a supplier's agent only: the submitted Purchase Invoices from that supplier, "
        "with their bill numbers, due dates, totals and what is still unpaid.",
        "inputSchema": {
            "type": "object",
            "properties": {"unpaid_only": {"type": "boolean"}, "limit": _SUPPLIER_LIMIT},
            "additionalProperties": False,
        },
    },
    {
        "name": "supplier_order",
        "description": "For a supplier's agent only: one submitted Purchase Order to that supplier, with "
        "its lines' items, quantities ordered and received, rates and dates.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "The Purchase Order's number"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "supplier_orders",
        "description": "For a supplier's agent only: the submitted Purchase Orders to that supplier, open "
        "ones unless include_done, with dates, status, total and how much is received and billed.",
        "inputSchema": {
            "type": "object",
            "properties": {"include_done": {"type": "boolean"}, "limit": _SUPPLIER_LIMIT},
            "additionalProperties": False,
        },
    },
)


def definition_digest(definition: dict[str, Any]) -> str:
    """SHA-256 of one served definition's name, description and input schema."""
    pinned = {key: definition.get(key) for key in ("name", "description", "inputSchema")}
    return hashlib.sha256(canonical_json(pinned).encode("utf-8")).hexdigest()


def tools_digest(digests: dict[str, str]) -> str:
    """One digest over every tool's: SHA-256 of ``{name: digest}``."""
    return hashlib.sha256(canonical_json(digests).encode("utf-8")).hexdigest()


def mismatch(gateway_name: str, description: str, input_schema: Any) -> str | None:
    """Why the gateway must drop this ``erpnext__*`` tool as ``search_tools``
    returned it, or None when it matches its pin."""
    name = gateway_name[len(ERPNEXT_PREFIX):] if gateway_name.startswith(ERPNEXT_PREFIX) else gateway_name
    expected = TOOL_DIGESTS.get(name)
    if expected is None:
        return "not pinned"
    got = definition_digest({"name": name, "description": description, "inputSchema": input_schema})
    if got != expected:
        return f"digest {got[:12]}… is not the pinned {expected[:12]}…"
    return None
