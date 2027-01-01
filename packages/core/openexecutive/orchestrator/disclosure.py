"""AI disclosure: a line on what the Executive sends saying it is an AI.

People the Executive writes to should be able to tell they are hearing from
an AI assistant. Plain code adds the line, never the prompt, so a reply the
model writes can't leave it out:

- **Mail** from the Executive's own mailbox gets ``mail_line()`` below the
  signature: the MCP gateway adds it to every Gmail / Outlook send and draft
  after the outbound gates pass (``with_mail_line``), which covers replies
  the model writes and the fixed mails code sends (``send_from_executive``).
  Mail only to the principal goes without it: they know.
- **Calendar invitations** get ``BARE_MAIL_LINE`` at the end of the event's
  description: every new event, and an update that writes one
  (``mcp_gateway._with_invite_line``).
- **Chat** (Slack, Telegram, Discord, Google Chat) gets the shorter
  ``chat_line()`` on the first message in a conversation, then again after
  ``CHAT_REPEAT`` of quiet (``with_chat_line``), so a busy channel isn't
  marked on every reply. What a conversation last saw is kept in memory, so
  a restart shows it once more.

Sends *as a person* (Act as me) are ``delegation.disclosure``'s.

``AI_DISCLOSURE`` turns it all off. ``AI_DISCLOSURE_MAIL_TEXT`` /
``AI_DISCLOSURE_CHAT_TEXT`` reword the mail and chat lines (never the
calendar one, which is always ``BARE_MAIL_LINE``); a text that doesn't say
"AI" is ignored for the built-in one. A line that can't be built is left
off, never a send refused for it; HTML that could hide the line is refused
(``hides_what_follows``).
"""
from __future__ import annotations

import html
import logging
import re
import threading
import time

from openexecutive.utils.product_name import executive_name

logger = logging.getLogger(__name__)

# Shown again in a conversation after this long without one.
CHAT_REPEAT = 24 * 60 * 60.0
# The most conversations remembered; the oldest go first.
_MAX_CONVERSATIONS = 5000

_SAYS_AI = re.compile(r"\bAI\b|artificial intelligence", re.IGNORECASE)
_MAIL_RULE = "---"

_lock = threading.Lock()
_last_shown: dict[str, float] = {}


def enabled() -> bool:
    from openexecutive.config import get_settings

    try:
        return getattr(get_settings(), "ai_disclosure", True) is True
    except Exception:
        return True


def says_ai(text: str) -> bool:
    """Whether ``text`` tells the reader they are dealing with an AI."""
    return bool(_SAYS_AI.search(text or ""))


def _custom(text: str, setting: str) -> str | None:
    text = " ".join((text or "").split())
    if not text:
        return None
    if says_ai(text):
        return text
    logger.warning("disclosure: %s doesn't say it's an AI, so the built-in line is used", setting)
    return None


def _company_name() -> str:
    try:
        from openexecutive.onboarding.profile_builder import load_or_create_profile

        return " ".join(load_or_create_profile().name.split())
    except Exception:
        return ""


def _principal_email() -> str:
    try:
        from openexecutive.people.registry import get_principal

        principal = get_principal()
        return (principal.email or "").strip() if principal is not None else ""
    except Exception:
        return ""


def mail_line() -> str:
    """The line under the Executive's mail."""
    from openexecutive.config import get_settings

    settings = get_settings()
    custom = _custom(settings.ai_disclosure_mail_text, "AI_DISCLOSURE_MAIL_TEXT")
    if custom:
        return custom
    name = executive_name()
    company = _company_name()
    line = f"{name} is an AI assistant working for {company}." if company else f"{name} is an AI assistant."
    contact = _principal_email()
    if contact:
        line += f" To reach a person, reply and ask, or write to {contact}."
    return line


def chat_line() -> str:
    """The shorter line on the Executive's chat messages."""
    from openexecutive.config import get_settings

    settings = get_settings()
    custom = _custom(settings.ai_disclosure_chat_text, "AI_DISCLOSURE_CHAT_TEXT")
    if custom:
        return custom
    return f"{executive_name()} · AI assistant"


# The line for mail to someone the roster never checked (the acknowledgement
# to a new sender): no name, company or address, like the message itself.
BARE_MAIL_LINE = "This message was sent by an AI assistant."

# Markup that can keep whatever follows it from showing: an unclosed comment,
# style or script, or text styled away. An HTML body with any of it isn't sent
# (``hides_what_follows``), so the line can't be hidden after it.
_HIDING = re.compile(
    r"<!--|<style|<script|<template|<noscript|<iframe|<object|<title|<textarea"
    r"|display\s*:\s*none|visibility\s*:\s*hidden"
    r"|(?:font-size|opacity|height)\s*:\s*0(?![.\d])|mso-hide",
    re.IGNORECASE,
)
_QUOTES = "\"'"
# A browser's tag whitespace: only these, not every Unicode space.
_SPACE = "\t\n\f\r "


def _ascii_letter(ch: str) -> bool:
    return ch.isascii() and ch.isalpha()


def _ends_inside_tag(text: str) -> bool:
    """Whether ``text`` ends inside a tag, or has a tag a browser could read
    differently from this scan: what follows could land inside it.

    One pass over the attributes as a browser reads them. A quote opens a
    value only right after an attribute's ``=``; a quote, ``=`` or ``<``
    anywhere else in a tag, and any ``<!`` but a doctype, count as hiding,
    so whatever this scan can't place for sure is refused."""
    out, name, before, attr, after, value_next, quoted, after_quoted, unquoted, doctype = range(10)
    state, quote = out, ""
    n = len(text)
    for i, ch in enumerate(text):
        if state == out:
            if ch == "<" and i + 1 < n:
                nxt = text[i + 1]
                if _ascii_letter(nxt):
                    state = name
                elif nxt == "/":
                    # "</" before anything but a letter is a comment to a browser.
                    if i + 2 < n and not _ascii_letter(text[i + 2]):
                        return True
                    state = name
                elif nxt == "?":
                    return True
                elif nxt == "!":
                    if text[i : i + 9].lower() != "<!doctype":
                        return True
                    state = doctype
        elif state == doctype:
            # A doctype ends at the first ">", quotes or not, as a browser reads it.
            if ch == ">":
                state = out
        elif state == quoted:
            if ch == quote:
                state = after_quoted
        elif ch == ">":
            state = out
        elif state == name:
            if ch in _SPACE:
                state = before
            elif ch in _QUOTES or ch in "=<":
                return True
        elif state == before:
            if ch in _QUOTES or ch in "=<":
                return True
            if ch not in _SPACE and ch != "/":
                state = attr
        elif state == attr:
            if ch in _SPACE:
                state = after
            elif ch == "=":
                state = value_next
            elif ch == "/":
                state = before
            elif ch in _QUOTES or ch == "<":
                return True
        elif state == after:
            if ch == "=":
                state = value_next
            elif ch in _QUOTES or ch == "<":
                return True
            elif ch not in _SPACE:
                state = before if ch == "/" else attr
        elif state == value_next:
            if ch in _QUOTES:
                state, quote = quoted, ch
            elif ch in "=<`":
                return True
            elif ch not in _SPACE:
                state = unquoted
        elif state == after_quoted:
            if ch in _QUOTES or ch in "=<":
                return True
            state = before if ch in _SPACE or ch == "/" else attr
        elif state == unquoted:
            if ch in _SPACE:
                state = before
            elif ch in _QUOTES or ch in "=<`":
                return True
    return state != out


def hides_what_follows(html_body: str) -> bool:
    """Whether text carries markup that could hide the line after it: the
    check for bodies sent as plain text (an Outlook "Text" event body). HTML
    goes through ``html_refusal``'s allowlist instead."""
    text = html_body or ""
    return bool(_HIDING.search(text) or _ends_inside_tag(text))


# The line's own look in HTML, so styles inherited from the body can't make
# it unreadable; the inline-block's own background keeps it readable over
# anything painted under the paragraph. Our own markup, outside the allowlist.
_HTML_LINE = (
    '<hr><p style="color:#000000;background-color:#ffffff;font-size:13px;line-height:1.4;'
    'font-family:Arial,sans-serif;text-align:left;white-space:normal;text-decoration:none;direction:ltr">'
    '<span style="display:inline-block;color:#000000;background-color:#ffffff">{line}</span></p>'
)


def _html_block(line: str) -> str:
    return _HTML_LINE.format(line=html.escape(line))


def _own_blocks() -> tuple[str, ...]:
    """Our own HTML line blocks, exactly as ``add_mail_line`` writes them."""
    blocks = [_html_block(BARE_MAIL_LINE)]
    try:
        blocks.append(_html_block(mail_line()))
    except Exception:
        logger.warning("disclosure: couldn't build the mail line", exc_info=True)
    return tuple(blocks)


def html_refusal(text: str, *, description: bool = False) -> str | None:
    """What in this HTML (or, with ``description``, a Google event
    description) keeps the line from going under it, in a few words, or
    ``None`` (``orchestrator.html_allowlist``)."""
    from openexecutive.orchestrator.html_allowlist import refusal

    return refusal(text or "", description=description, own=_own_blocks())


def _ends_with_line(body: str, line: str, *, as_html: bool) -> bool:
    """Whether ``body`` already ends with the line *as shown*: in a quoted
    earlier message or a comment it doesn't count."""
    if as_html:
        from openexecutive.utils.html_tags import strip_tags

        body = html.unescape(strip_tags(body, repl="\n"))
    lines = body.rstrip().splitlines()
    return bool(lines) and lines[-1].strip() == line


def add_mail_line(body: str, *, as_html: bool = False, bare: bool = False) -> str:
    """``body`` with the mail line below it, once."""
    try:
        line = BARE_MAIL_LINE if bare else mail_line()
    except Exception:
        logger.warning("disclosure: couldn't build the mail line", exc_info=True)
        return body
    if as_html:
        # Present only as exactly our own block: the same words in other
        # markup (styled away, say) get the real line after them.
        block = _html_block(line)
        if body.rstrip().endswith(block):
            return body
        return f"{body}{block}"
    if _ends_with_line(body, line, as_html=False):
        return body
    return f"{body.rstrip()}\n\n{_MAIL_RULE}\n{line}"


def with_mail_line(
    body: str, *, recipients: list[str] | None = None, as_html: bool = False, bare: bool = False,
) -> str:
    """The Executive's mail body as it should go: with the line, unless
    disclosure is off or it only goes to the principal. ``bare`` uses
    ``BARE_MAIL_LINE``, for a recipient the roster never checked."""
    if not isinstance(body, str) or not applies(recipients):
        return body
    return add_mail_line(body, as_html=as_html, bare=bare)


def applies(recipients: list[str] | None = None) -> bool:
    """Whether mail to ``recipients`` gets the line: disclosure is on and it
    doesn't only go to the principal (unknown recipients count as others)."""
    if not enabled():
        return False
    if recipients:
        principal = _principal_email().lower()
        if principal and all(r.strip().lower() == principal for r in recipients):
            return False
    return True


def with_chat_line(text: str, conversation: str, *, now: float | None = None) -> str:
    """``text`` as it should go to ``conversation`` (any stable key for one
    chat, DM or thread): with the chat line when that conversation hasn't
    had one for ``CHAT_REPEAT``."""
    if not enabled() or not isinstance(text, str) or not text.strip():
        return text
    try:
        line = chat_line()
    except Exception:
        logger.warning("disclosure: couldn't build the chat line", exc_info=True)
        return text
    if line in text:
        return text
    at = time.time() if now is None else now
    with _lock:
        last = _last_shown.get(conversation)
        if last is not None and at - last < CHAT_REPEAT:
            return text
        _last_shown.pop(conversation, None)
        _last_shown[conversation] = at
        while len(_last_shown) > _MAX_CONVERSATIONS:
            _last_shown.pop(next(iter(_last_shown)))
    return f"{text.rstrip()}\n\n_{line}_"


def reset() -> None:
    """Forget which conversations have seen the chat line (tests)."""
    with _lock:
        _last_shown.clear()
