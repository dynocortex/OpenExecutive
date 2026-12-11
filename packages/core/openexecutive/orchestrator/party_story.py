"""A customer's or supplier's story, told in a person's own turn.

Two reads, each live, each as the person asking:

1. **The ERP's side**: oe_connector's ``party_activity``
   (``erpnext__party_activity``, ``STORY_TOOL``), one call for one party in
   one company, as the person's own ERPNext user, signed with ``purpose:
   "story"`` (``erpnext_caller.story_turn``, ``mint``).
2. **Their own side**: ``my_dealings_with`` (``orchestrator.mail_read_tools``),
   an Act as me read of their own mailbox and calendar with the web domains
   their party links give that party (``people.party_links.domains_for``),
   and for the principal their People contacts there.

The contract with oe_connector is ``tests/fixtures/erpnext/party_activity_vector.json``,
byte copied from oe_connector.

**Where.** Only a person's own private conversation in this app's own web
Conversations (``surface_refusal``), with ``ERPNEXT_PARTY_STORY`` on. Every
other surface is refused by name, before any other gate sees the call (the
chat loop, ``loop_refusal``; the gateway and the handler again): ERPNext's
panel and a host page's turn (the desk's own Conversations screen sends
those) are pointed to the full view, and so is every chat app (Slack,
Discord, Telegram, Google Chat), a chat app's conversation continued in the
web app (its id is in a chat app's namespace, and the chat app reads it
back), a conversation the speaker doesn't own (the session store's owner),
an email, a conversation others read (the principal's included), a demo
person's turn, another AI app's, a queued or unattended run, a replay, a
script and any code marker. Tool search hides
``party_activity`` wherever it is refused.

**Caps.** ``CALLS_PER_TURN`` calls of each tool a turn, each taken before
the call's first await (a round's calls run together).

**Off** (``ERPNEXT_PARTY_STORY`` unset): neither tool is offered or run.

**Logs.** Refusals and counts only, by code: never a party's name, an
address, a domain or a subject.
"""
from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any

from openexecutive.orchestrator.erpnext_caller import STORY_TOOL

logger = logging.getLogger(__name__)

# An eval's stand-in for the ERP's story read (evals.party_story_stub), bound
# by the eval runner around one scenario's turn and nowhere else. It stands
# in for the switch and per-person access on that turn (story_on,
# erpnext_caller.story_turn), for the session store's word that the
# conversation is the speaker's (speakers_own: the eval's own session, never
# stored), and for the speaker's party links (mail_read_tools). Every other
# rule of the turn still applies, and nothing reaches the ERP: the stand-in
# answers party_activity itself. mint never reads it: its own ownership
# check asks the session store alone (speakers_own(store_only=True)).
eval_story: ContextVar[Any] = ContextVar("party_story_eval", default=None)

MY_DEALINGS_WITH = "my_dealings_with"
# Calls of each tool a turn: two stories at most.
CALLS_PER_TURN = 2
# The contract's arguments (the vector).
PARTY_TYPES: tuple[str, ...] = ("Customer", "Supplier")
NAME_MAX = 140
ARGUMENT_KEYS = frozenset({"party_type", "party", "company"})
REQUIRED_KEYS = frozenset({"party_type", "party"})
# The chat apps a story is never told in.
CHAT_APPS = frozenset({"slack", "discord", "telegram", "google_chat"})

# Where a story is told, for the panel and a host page's turn (the desk's own
# Conversations screen sends host turns).
FULL_VIEW = (
    "A customer's or supplier's story is told in Conversations' full view. "
    "Answer from list_records and get_record here."
)
_OWN_CONVERSATION = (
    "A customer's or supplier's story is told only in a person's own private "
    "conversation in Conversations, in the web app. Say so in a sentence, and "
    "suggest asking there."
)
_WORDS: dict[str, str] = {
    "story-off": (
        "A customer's or supplier's story isn't offered on this install. Answer "
        "from list_records and get_record."
    ),
    "story-no-turn": _OWN_CONVERSATION,
    "story-panel": FULL_VIEW,
    "story-host": FULL_VIEW,
    "story-demo": (
        "This is a demo account, and a customer's or supplier's story isn't told "
        "here. Answer from list_records and get_record."
    ),
    "story-unattended": (
        "A customer's or supplier's story is told only while the person is in the "
        "conversation, never in a run nobody is watching. Say so; they can ask in "
        "Conversations."
    ),
    "story-ai-app": _OWN_CONVERSATION,
    "story-email": _OWN_CONVERSATION,
    "story-chat-app": (
        "A customer's or supplier's story is told only in Conversations, in the web "
        "app, never in a chat app. Say so in a sentence, and suggest asking there."
    ),
    "story-not-web": _OWN_CONVERSATION,
    "story-not-yours": (
        "A customer's or supplier's story is told only in a conversation of the person's "
        "own, and this one isn't theirs. Say so, and suggest asking in a conversation of "
        "their own in Conversations."
    ),
    "story-shared": (
        "A customer's or supplier's story is told only in a conversation nobody "
        "else reads, and others can read this one. Say so, and suggest asking in a "
        "conversation of their own in Conversations."
    ),
    "story-replay": _OWN_CONVERSATION,
    "story-in-script": (
        "A customer's or supplier's story is never read from a script. Call it "
        "directly instead."
    ),
    "story-marker": _OWN_CONVERSATION,
    "story-in-workflow": (
        "A customer's or supplier's story is never read in a workflow; it is told only in a person's "
        "own private conversation in Conversations."
    ),
    "story-not-own-turn": _OWN_CONVERSATION,
}

CAP_REFUSAL = (
    f"this turn has told {CALLS_PER_TURN} stories already, the most a turn tells. Say "
    "what you found, and that the person can ask again in their next message."
)


def story_on() -> bool:
    """``ERPNEXT_PARTY_STORY``, or an eval's stand-in bound for its turn
    (``eval_story``). Fails closed."""
    from openexecutive.orchestrator.erpnext_caller import party_story_on

    return party_story_on() or eval_story.get() is not None


def words(reason: str) -> str:
    """The words the model reads for a refusal ``reason``."""
    return _WORDS.get(reason, _OWN_CONVERSATION)


def surface_refusal(session: Any) -> tuple[str, str] | None:
    """Why a customer's or supplier's story isn't told on ``session``'s
    turn, as a reason code and the words for the model, or None on a
    person's own private turn in this app's own web Conversations. Plain
    code, from the session's flags, the route marks and the code markers;
    never raises (an error refuses)."""
    try:
        return _surface_refusal(session)
    except Exception:
        logger.warning("party_story: couldn't read the turn — refusing", exc_info=True)
        return "story-no-turn", words("story-no-turn")


def speakers_own(session: Any, *, store_only: bool = False) -> bool:
    """Whether the session store says ``session``'s conversation is its
    speaker's own: a stored row whose owner is the turn's
    ``caller_person_id``. The web chat route stores the row, with its owner,
    before the turn runs, so a row that is missing or ownerless, or another
    person's, is never the speaker's. Fails closed."""
    try:
        from openexecutive.memory import episodic, session_store

        pid = getattr(session, "caller_person_id", None)
        session_id = str(getattr(session, "session_id", "") or "")
        if not isinstance(pid, int) or isinstance(pid, bool) or not session_id:
            return False
        case = None if store_only else eval_story.get()
        if case is not None:
            # The eval's own turn: the runner binds the stand-in to that
            # session alone, which no store holds.
            return bool(getattr(case, "session_id", "")) and case.session_id == session_id
        exists, owner = session_store.get_session_owner(session_id, db_path=episodic.DB_PATH)
        return exists and owner is not None and owner == pid
    except Exception:
        logger.warning("party_story: couldn't read whose conversation it is — refusing", exc_info=True)
        return False


def _surface_refusal(session: Any) -> tuple[str, str] | None:
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.schedule_tools import erpnext_panel_turn, host_turn

    def refused(reason: str) -> tuple[str, str]:
        return reason, words(reason)

    if not story_on():
        return refused("story-off")
    if session is None:
        return refused("story-no-turn")
    route = erpnext_caller.route_turn_kind()
    channel = str(getattr(session, "origin_channel", "") or "").strip().lower()
    if erpnext_panel_turn(session) or route == erpnext_caller.ROUTE_PANEL or channel == "erpnext":
        return refused("story-panel")
    if host_turn(session) or route == erpnext_caller.ROUTE_HOST:
        return refused("story-host")
    if getattr(session, "demo_caller", False) is not False:
        return refused("story-demo")
    if getattr(session, "unattended", False) is not False or getattr(session, "run_for_person_id", None) is not None:
        return refused("story-unattended")
    if getattr(session, "from_mcp_client", False) is not False or route == erpnext_caller.ROUTE_AI_APP:
        return refused("story-ai-app")
    if channel == "email" or str(getattr(session, "email_from", None) or ""):
        return refused("story-email")
    if channel in CHAT_APPS:
        return refused("story-chat-app")
    if channel or getattr(session, "from_web_chat", False) is not True:
        return refused("story-not-web")
    from openexecutive.memory.conversation_ids import channel_namespaced

    # A chat app's conversation continued in the web app: the chat app reads
    # what is said in it back (a Slack thread its next mention replays).
    if channel_namespaced(str(getattr(session, "session_id", "") or "")):
        return refused("story-chat-app")
    if getattr(session, "shared_chat", False) is not False or getattr(session, "sender_off_team", False) is not False:
        return refused("story-shared")
    from openexecutive.memory.history_chat import private_chat

    if not private_chat(session):
        return refused("story-shared")
    if not speakers_own(session):
        return refused("story-not-yours")
    if getattr(session, "replay", False) is not False:
        return refused("story-replay")
    if erpnext_caller.in_script_call():
        return refused("story-in-script")
    if erpnext_caller.in_workflow_call():
        return refused("story-in-workflow")
    if route or erpnext_caller.any_marker_bound():
        return refused("story-marker")
    return None


def refusal_error(label: str, reason: str) -> str:
    """The JSON error tool_result for a story call refused for ``reason``."""
    logger.info("party_story: %s refused (%s)", "party_activity" if label != MY_DEALINGS_WITH else label, reason)
    return json.dumps({"error": f"{str(label)[:200]} is not available here: {words(reason)} Do not retry."})


def story_call(tool_name: object, tool_input: Any) -> str | None:
    """Which of the story's tools this tool use is (``STORY_TOOL`` or
    ``MY_DEALINGS_WITH``), or None: a ``call_tool`` naming
    ``erpnext__party_activity`` in any spelling, or ``my_dealings_with``."""
    if tool_name == MY_DEALINGS_WITH:
        return MY_DEALINGS_WITH
    if tool_name != "call_tool" or not isinstance(tool_input, dict):
        return None
    named = tool_input.get("name")
    if isinstance(named, str) and named.strip().lower().replace("-", "_") == STORY_TOOL:
        return STORY_TOOL
    return None


def loop_refusal(tool_use: dict[str, Any]) -> str | None:
    """The chat loop's check, before any gate or the owner's level sees the
    call: a story tool on a turn that may not tell one gets its refusal as
    the result (never an Approve card), anything else None."""
    from openexecutive.orchestrator.schedule_tools import current_session

    which = story_call(tool_use.get("name"), tool_use.get("input"))
    if which is None:
        return None
    why = surface_refusal(current_session.get())
    if why is None:
        return None
    label = MY_DEALINGS_WITH if which == MY_DEALINGS_WITH else STORY_TOOL
    return refusal_error(label, why[0])


def arguments_refusal(arguments: object) -> str | None:
    """Why a ``party_activity`` call doesn't fit the contract's arguments, or
    None: ``party_type`` (Customer or Supplier), ``party`` and an optional
    ``company`` (each a string of 1 to 140 characters), nothing else."""
    if not isinstance(arguments, dict):
        return "Its arguments are an object: party_type, party and, where several, company."
    keys = set(arguments)
    if not keys >= REQUIRED_KEYS or not keys <= ARGUMENT_KEYS:
        return "It takes party_type (Customer or Supplier), party and, where several companies, company; nothing else."
    if arguments["party_type"] not in PARTY_TYPES:
        return "party_type is Customer or Supplier."
    for key in keys - {"party_type"}:
        value = arguments[key]
        if not isinstance(value, str) or not value.strip() or len(value) > NAME_MAX:
            return f"{key} is a name of 1 to {NAME_MAX} characters."
    return None


def take_story_slot() -> bool:
    """Take one of the turn's ``CALLS_PER_TURN`` ``party_activity`` calls,
    or say none is left. Synchronous, so the gateway takes it before its
    first await. No turn bound: none (fails closed)."""
    from openexecutive.orchestrator import outside_content

    state = outside_content.current()
    if state is None or state.story_reads >= CALLS_PER_TURN:
        return False
    state.story_reads += 1
    return True
