"""What each kind of ERP document is called where a person reads it: one
list, in the product's words, never a DocType name ("purchase order", not
"Purchase Order"; "payment reminder", not "Dunning"; "task", not "ToDo").

Every text the server builds about a kind (a card's chip, a refusal) takes
its words from here, and each draft card carries them (``kind_words``,
GET /erpnext/drafts), so the web app and a host such as ERPNext's desk show
them as they come, with no list of their own.
"""
from __future__ import annotations

# A kind's name and its plural, for every DocType a card may draft, change,
# comment on or hold.
DOCTYPE_WORDS: dict[str, tuple[str, str]] = {
    "ToDo": ("task", "tasks"),
    "Task": ("project task", "project tasks"),
    "Material Request": ("material request", "material requests"),
    "Quotation": ("quotation", "quotations"),
    "Purchase Order": ("purchase order", "purchase orders"),
    "Dunning": ("payment reminder", "payment reminders"),
    "Stock Entry": ("stock entry", "stock entries"),
    "Sales Order": ("sales order", "sales orders"),
    "Sales Invoice": ("sales invoice", "sales invoices"),
    "Purchase Invoice": ("purchase invoice", "purchase invoices"),
    "Purchase Receipt": ("purchase receipt", "purchase receipts"),
    "Delivery Note": ("delivery note", "delivery notes"),
    "Customer": ("customer", "customers"),
    "Supplier": ("supplier", "suppliers"),
    "Item": ("item", "items"),
    "Project": ("project", "projects"),
    "Bank Transaction": ("bank line", "bank lines"),
    "OE Dispute": ("dispute", "disputes"),
}
# What a new draft of these is: a Sales Invoice drafted here is only ever a
# credit note, a Delivery Note only a return (integrations.erpnext_drafts).
DRAFTED_AS: dict[str, tuple[str, str]] = {
    "Sales Invoice": ("credit note", "credit notes"),
    "Delivery Note": ("return delivery", "return deliveries"),
}
_UNKNOWN = ("document", "documents")


def _words(doctype: object, operation: object) -> tuple[str, str]:
    # A doctype read from a stored payload is untrusted: anything but a
    # string is a kind this list doesn't know, never an error.
    key = doctype if isinstance(doctype, str) else ""
    operation = operation if isinstance(operation, str) else None
    if (operation or "create") == "create" and key in DRAFTED_AS:
        return DRAFTED_AS[key]
    return DOCTYPE_WORDS.get(key, _UNKNOWN)


def kind_words(doctype: object, operation: object = "create") -> str:
    """A kind's name: "purchase order", or "credit note" for a drafted
    Sales Invoice. "document" for a kind this list doesn't know."""
    return _words(doctype, operation)[0]


def kind_plural(doctype: object, operation: object = "create") -> str:
    """A kind's plural: "purchase orders"."""
    return _words(doctype, operation)[1]


def with_article(words: str) -> str:
    """"a purchase invoice", "an item"."""
    return f"{'an' if words[:1].lower() in 'aeiou' else 'a'} {words}"


def capitalised(words: str) -> str:
    return words[:1].upper() + words[1:]
