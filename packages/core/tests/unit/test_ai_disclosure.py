"""AI disclosure (orchestrator/disclosure.py, delegation/disclosure.py): the
line on what the Executive sends, and on replies sent as a person."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.routes import delegation as route
from openexecutive.delegation import disclosure as owner_disclosure
from openexecutive.memory import episodic
from openexecutive.orchestrator import disclosure
from openexecutive.orchestrator.mcp_gateway import _with_disclosure, _with_invite_line
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

OWNER = "olivia@co.example"
HEADERS = {"x-caller-email": OWNER}


@pytest.fixture(autouse=True)
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "episodic.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(people_store, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *a, **k: None)
    monkeypatch.setattr(disclosure, "_company_name", lambda: "Acme Corp")
    for var in (
        "AI_DISCLOSURE", "AI_DISCLOSURE_MAIL_TEXT", "AI_DISCLOSURE_CHAT_TEXT",
        "AI_DISCLOSURE_HANDLE_IT", "AI_DISCLOSURE_APPROVED_SENDS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("EXEC_DISPLAY_NAME", "Ava")
    people_store.upsert_person(full_name="Olivia Owner", is_principal=True, email=OWNER)
    people_registry.invalidate()
    disclosure.reset()
    yield path
    people_registry.invalidate()
    disclosure.reset()


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)


# ── the Executive's mail ──────────────────────────────────────────────────────


def test_an_unset_name_is_the_products_on_both_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    # Same wording, only the name changes: a named install's lines carry its name.
    monkeypatch.delenv("EXEC_DISPLAY_NAME", raising=False)
    monkeypatch.setenv("OE_PRODUCT_NAME", "Dynocortex")
    assert disclosure.chat_line() == "Dynocortex · AI assistant"
    assert disclosure.mail_line().startswith("Dynocortex is an AI assistant working for Acme Corp.")
    monkeypatch.delenv("OE_PRODUCT_NAME", raising=False)
    assert disclosure.chat_line() == "Open Executive · AI assistant"



def test_the_mail_line_names_the_executive_the_company_and_the_owner() -> None:
    assert disclosure.mail_line() == (
        "Ava is an AI assistant working for Acme Corp. To reach a person, reply and ask, "
        "or write to olivia@co.example."
    )
    body = disclosure.with_mail_line("Hi Joe,\n\nThanks.\n\nAva\n", recipients=["joe@x.example"])
    assert body == f"Hi Joe,\n\nThanks.\n\nAva\n\n---\n{disclosure.mail_line()}"
    # Once: a body that already has it is left alone.
    assert disclosure.with_mail_line(body, recipients=["joe@x.example"]) == body


def test_mail_only_to_the_owner_goes_without_it() -> None:
    assert disclosure.with_mail_line("Your brief.", recipients=["Olivia@co.example"]) == "Your brief."
    assert disclosure.mail_line() in disclosure.with_mail_line("Hi", recipients=[OWNER, "joe@x.example"])


def test_html_mail_gets_an_escaped_paragraph() -> None:
    out = disclosure.with_mail_line("<p>Hi</p>", recipients=["joe@x.example"], as_html=True)
    assert out.startswith("<p>Hi</p><hr><p")
    assert "Acme Corp" in out and "<script" not in out


def test_a_rewording_must_still_say_it_is_an_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, AI_DISCLOSURE_MAIL_TEXT="Sent by Ava for Acme.")
    assert "AI assistant" in disclosure.mail_line()
    _env(monkeypatch, AI_DISCLOSURE_MAIL_TEXT="Ava is Acme's AI helper.", AI_DISCLOSURE_CHAT_TEXT="Ava (AI)")
    assert disclosure.mail_line() == "Ava is Acme's AI helper."
    assert disclosure.chat_line() == "Ava (AI)"


def test_off_nothing_is_added(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, AI_DISCLOSURE="false")
    assert disclosure.with_mail_line("Hi", recipients=["joe@x.example"]) == "Hi"
    assert disclosure.with_chat_line("Hi", "slack:s1") == "Hi"
    assert _with_disclosure("google_workspace__send_gmail_message", "google_workspace__send_gmail_message",
                            {"to": "joe@x.example", "body": "Hi"})["body"] == "Hi"


@pytest.mark.parametrize("tool", ["google_workspace__send_gmail_message", "google_workspace__draft_gmail_message"])
def test_gmail_sends_and_drafts_get_it(tool: str) -> None:
    sent = {"to": "joe@x.example", "subject": "Re: terms", "body": "Thanks."}
    out = _with_disclosure(tool, tool, sent)
    assert out["body"].endswith(disclosure.mail_line())
    assert sent["body"] == "Thanks."  # a copy: what the gates and records saw stays
    html = _with_disclosure(tool, tool, {**sent, "body": "<p>Thanks.</p>", "body_format": "html"})
    assert html["body"].startswith("<p>Thanks.</p><hr>")
    to_owner = _with_disclosure(tool, tool, {**sent, "to": OWNER})
    assert to_owner["body"] == "Thanks."


# ── calendar invitations ─────────────────────────────────────────────────────

GCAL = "google_workspace__manage_event"


def _gcal(**over: Any) -> dict[str, Any]:
    return {"action": "create", "summary": "Pilot", "attendees": ["joe@x.example"], **over}


def test_an_invitation_ends_with_the_line_that_names_nobody() -> None:
    sent = _gcal(description="Agenda: the pilot dates.")
    out = _with_invite_line(GCAL, GCAL, sent)
    assert out["description"] == f"Agenda: the pilot dates.\n\n---\n{disclosure.BARE_MAIL_LINE}"
    assert sent["description"] == "Agenda: the pilot dates."  # a copy
    assert _with_invite_line(GCAL, GCAL, _gcal())["description"] == disclosure.BARE_MAIL_LINE
    respelled = _with_invite_line(GCAL, GCAL, _gcal(Description="Agenda"))
    assert "Description" not in respelled and respelled["description"].endswith(disclosure.BARE_MAIL_LINE)


@pytest.mark.parametrize("over", [
    {"attendees": []},
    {"attendees": [OWNER]},
    {"attendees": [{"email": "joe@x.example", "address": OWNER}]},
    {"attendees": '["eve@x.example"]'},
    {"action": None, "Action": "create"},
])
def test_every_new_event_gets_it_whoever_it_invites(over: dict[str, Any]) -> None:
    """No guest list is read, so a guest added later, or one in an odd shape,
    is never sent an event without it."""
    out = _with_invite_line(GCAL, GCAL, _gcal(description="Agenda", **over))
    assert out["description"] == f"Agenda\n\n---\n{disclosure.BARE_MAIL_LINE}"


def test_an_update_that_writes_a_description_gets_it_and_one_that_doesnt_is_left() -> None:
    rewritten = _with_invite_line(GCAL, GCAL, {"action": "update", "event_id": "e1", "description": "New text"})
    assert rewritten["description"] == f"New text\n\n---\n{disclosure.BARE_MAIL_LINE}"
    added_guest = {"action": "update", "event_id": "e1", "attendees": ["joe@x.example"], "send_updates": "all"}
    assert _with_invite_line(GCAL, GCAL, added_guest) == added_guest


@pytest.mark.parametrize("action", ["delete", "rsvp"])
def test_a_delete_or_rsvp_is_left_as_it_is(action: str) -> None:
    sent = {"action": action, "event_id": "e1", "description": "x"}
    assert _with_invite_line(GCAL, GCAL, sent) == sent


def test_an_update_with_a_null_description_keeps_the_events_own_text() -> None:
    moved = {"action": "update", "event_id": "e1", "start_time": "2026-01-02T10:00:00Z", "description": None}
    assert _with_invite_line(GCAL, GCAL, moved) == moved
    respelled = {"action": "update", "event_id": "e1", "Description": None}
    assert _with_invite_line(GCAL, GCAL, respelled) == respelled
    upd, upd_n = "microsoft_365__update-calendar-event", "microsoft_365__update_calendar_event"
    outlook = {"body": {"start": {"dateTime": "2026-01-02T10:00:00"}, "body": None}}
    assert _with_invite_line(upd, upd_n, outlook) == outlook
    null_content = {"body": {"body": {"contentType": "html", "content": None}}}
    assert _with_invite_line(upd, upd_n, null_content) == null_content


def test_a_delete_spelled_beside_an_update_doesnt_skip_it() -> None:
    sent = {"action": "update", "Action": "delete", "event_id": "e1", "description": "New text"}
    out = _with_invite_line(GCAL, GCAL, sent)
    assert out["description"] == f"New text\n\n---\n{disclosure.BARE_MAIL_LINE}"


@pytest.mark.parametrize("text", ["Agenda <!--", 'Agenda <span style="display:none">', "Agenda <a title='"])
def test_a_google_description_that_could_hide_it_is_refused(text: str) -> None:
    assert "refusing" in _with_invite_line(GCAL, GCAL, _gcal(description=text))


def test_mail_html_ending_in_an_open_tag_is_refused() -> None:
    assert disclosure.hides_what_follows("<p>Hi</p><a title='")
    assert disclosure.hides_what_follows("<p>Hi</p><title>")
    assert not disclosure.hides_what_follows("<p>Costs < 5k</p>")
    assert disclosure.hides_what_follows("Agenda <a title='x>")
    assert not disclosure.hides_what_follows("<a title='x>y'>link</a>")
    # A quote opens a value only after "=": here it is part of a name, so the
    # value 'x" > never closes and the tag never ends.
    assert disclosure.hides_what_follows("""<a b"c='x" >""")
    assert disclosure.hides_what_follows("<a title = 'x>")
    # A quote, "=" or "<!" where a browser could read the tag differently is
    # refused, whichever way the browser would go.
    for odd in (
        """<a b"c=d>ok</a>""",
        "Agenda <a x=y'>a</a> <b t='>",
        "<a href=x' >t",
        "A <a x=a='b>a</a> <b t='>",
        "A <a x=='b>a</a> <b t='>",
        "A <!x='> <b t='>",
        # Only TAB, LF, FF, CR and space end a name; other spaces are part of it.
        "<a\xa0b=' c='y>",
        "<a\x0bb=' c='y>",
        "<a\u2003b=' c='y>",
        "</ x='> <b t='>",
        "<? <b t='> <i q='>",
        "<!doctype x='> <b t='>",
        "<\u00e9 x='> <b t='>",
        "<a x=\u00a0'>a</a> <b t='>",
        "<a x=\x0b'>a</a> <b t='>",
    ):
        assert disclosure.hides_what_follows(odd), odd
    for fine in (
        "<!DOCTYPE html><p>Hi</p>",
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
        '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd"><p>Hi</p>',
        '<p style="color:#666;font-size:12px">Hi</p><br/><img src=x alt="">',
        "A <b t='x'>ok</b> </a >",
        "it's 5<6 isn't it",
    ):
        assert not disclosure.hides_what_follows(fine), fine


def test_the_open_tag_check_is_linear() -> None:
    import time

    started = time.perf_counter()
    disclosure.hides_what_follows("<a" * 20000 + ">")
    assert time.perf_counter() - started < 0.5


def test_no_invitation_line_when_disclosure_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, AI_DISCLOSURE="false")
    sent = _gcal(description="Agenda")
    assert _with_invite_line(GCAL, GCAL, sent) == sent


def test_an_outlook_invitation_gets_it_and_refuses_markup_that_hides_it() -> None:
    tool, normal = "microsoft_365__create-calendar-event", "microsoft_365__create_calendar_event"
    event = {"subject": "Pilot", "attendees": [{"emailAddress": {"address": "joe@x.example"}, "type": "required"}]}
    plain = _with_invite_line(tool, normal, {"body": {**event, "body": {"contentType": "Text", "content": "Agenda"}}})
    assert plain["body"]["body"]["content"] == f"Agenda\n\n---\n{disclosure.BARE_MAIL_LINE}"
    assert plain["body"]["attendees"] == event["attendees"]
    bare = _with_invite_line(tool, normal, {"body": event})
    assert bare["body"]["body"] == {"contentType": "Text", "content": disclosure.BARE_MAIL_LINE}
    html = _with_invite_line(tool, normal, {"body": {**event, "body": {"contentType": "HTML", "content": "<p>Hi</p>"}}})
    assert html["body"]["body"]["content"].startswith("<p>Hi</p><hr>")
    hidden = {"body": {**event, "body": {"contentType": "HTML", "content": "<p>Hi</p><!--"}}}
    assert "refusing" in _with_invite_line(tool, normal, hidden)
    upd, upd_n = "microsoft_365__update-calendar-event", "microsoft_365__update_calendar_event"
    update = {"body": {**event, "body": {"contentType": "Text", "content": "New text"}}}
    assert _with_invite_line(upd, upd_n, update)["body"]["body"]["content"].endswith(disclosure.BARE_MAIL_LINE)
    times_only = {"body": {"start": {"dateTime": "2026-01-01T10:00:00"}}}
    assert _with_invite_line(upd, upd_n, times_only) == times_only


def test_an_outlook_invitation_in_any_key_case_gets_one_body_with_it() -> None:
    tool, normal = "microsoft_365__create-calendar-event", "microsoft_365__create_calendar_event"
    event = {"Attendees": [{"EmailAddress": {"Address": "joe@x.example"}}], "Body": {"ContentType": "HTML", "Content": "<p>Hi</p>"}}
    out = _with_invite_line(tool, normal, {"Body": event})
    assert list(out) == ["body"] and "Body" not in out["body"]
    assert out["body"]["body"]["contentType"] == "HTML"
    assert out["body"]["body"]["content"].startswith("<p>Hi</p><hr>")
    hidden = {"body": {"Body": {"ContentType": "HTML", "Content": "<p>Hi</p><!--"}}}
    assert "refusing" in _with_invite_line(tool, normal, hidden)


def test_outlook_sends_replies_and_drafts_get_it() -> None:
    message = {
        "subject": "Plan",
        "body": {"contentType": "Text", "content": "Attached."},
        "toRecipients": [{"emailAddress": {"address": "joe@x.example"}}],
    }
    sent = _with_disclosure("microsoft_365__send-mail", "microsoft_365__send_mail",
                            {"body": {"Message": message, "SaveToSentItems": True}})
    assert sent["body"]["SaveToSentItems"] is True
    assert sent["body"]["Message"]["body"]["content"].endswith(disclosure.mail_line())
    reply = _with_disclosure("microsoft_365__reply-mail-message", "microsoft_365__reply_mail_message",
                             {"messageId": "m1", "body": {"Comment": "Sounds good."}})
    assert reply["body"]["Comment"].startswith("Sounds good.<hr><p")
    assert disclosure.mail_line() in reply["body"]["Comment"]
    draft = _with_disclosure("microsoft_365__create-draft-email", "microsoft_365__create_draft_email",
                             {"body": message})
    assert draft["body"]["body"]["content"].endswith(disclosure.mail_line())
    # Sending a draft already made sends it as it is.
    args = {"messageId": "d1"}
    assert _with_disclosure("microsoft_365__send-draft-message", "microsoft_365__send_draft_message", args) is args
    # A shape it doesn't know is left as it is.
    odd: dict[str, Any] = {"body": "plain"}
    assert _with_disclosure("microsoft_365__send-mail", "microsoft_365__send_mail", odd) is odd


def test_html_that_could_hide_the_line_is_refused() -> None:
    tool = "google_workspace__send_gmail_message"
    for hiding in ("<p>Hi</p><!--", '<p>Hi</p><div style="display: none">', "<p>Hi</p><style>",
                   '<span style="font-size:0">'):
        out = _with_disclosure(tool, tool, {"to": "joe@x.example", "body": hiding, "body_format": "html"})
        assert isinstance(out, str) and "plain text" in out
    fine = _with_disclosure(tool, tool, {"to": "joe@x.example", "body": '<p style="font-size:14px">Hi</p>',
                                         "body_format": "html"})
    assert isinstance(fine, dict)
    # The owner's own HTML (a brief) goes as it is.
    own = _with_disclosure(tool, tool, {"to": OWNER, "body": "<style>p{}</style>", "body_format": "html"})
    assert isinstance(own, dict) and own["body"] == "<style>p{}</style>"
    reply = _with_disclosure("microsoft_365__reply-mail-message", "microsoft_365__reply_mail_message",
                             {"messageId": "m1", "body": {"Comment": "Ok <!--"}})
    assert isinstance(reply, str)


def test_the_line_counts_only_at_the_end_of_what_shows() -> None:
    line = disclosure.mail_line()
    quoted = f"New reply.\n\nOn Monday Ava wrote:\n> Old reply.\n> ---\n> {line}\n"
    assert disclosure.with_mail_line(quoted, recipients=["joe@x.example"]).endswith(f"---\n{line}")
    hidden = f"<p>New reply.</p><p hidden-title='{line}'></p>"
    assert disclosure.with_mail_line(hidden, recipients=["joe@x.example"], as_html=True).endswith("</p>")
    assert disclosure.with_mail_line(hidden, recipients=["joe@x.example"], as_html=True).count("<hr>") == 1


def test_the_bare_line_names_nobody() -> None:
    tool = "google_workspace__send_gmail_message"
    out = _with_disclosure(tool, tool, {"to": "new@x.example", "body": "Thanks."}, bare=True)
    assert isinstance(out, dict)
    assert out["body"] == f"Thanks.\n\n---\n{disclosure.BARE_MAIL_LINE}"
    assert "Acme" not in out["body"] and OWNER not in out["body"]


# ── chat ──────────────────────────────────────────────────────────────────────


def test_chat_gets_it_once_a_day_per_conversation() -> None:
    first = disclosure.with_chat_line("Two exceptions were approved.", "slack:s1", now=1000.0)
    assert first == "Two exceptions were approved.\n\n_Ava · AI assistant_"
    assert disclosure.with_chat_line("Dana and the CFO.", "slack:s1", now=2000.0) == "Dana and the CFO."
    assert disclosure.with_chat_line("Hello.", "slack:s2", now=2000.0).endswith("_Ava · AI assistant_")
    later = 1000.0 + disclosure.CHAT_REPEAT + 1
    assert disclosure.with_chat_line("Morning.", "slack:s1", now=later).endswith("_Ava · AI assistant_")
    assert disclosure.with_chat_line("", "slack:s3") == ""


def test_agent_messages_to_a_channel_carry_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from openexecutive.orchestrator import broadcast_tools

    posted: list[str] = []

    async def post(channel_id: str, text: str) -> dict[str, Any]:
        posted.append(text)
        return {"status": "sent"}

    monkeypatch.setattr(broadcast_tools, "_post_slack_channel", post)
    asyncio.run(broadcast_tools._dispatch("slack", "C1", "Q3 burn trending high"))
    asyncio.run(broadcast_tools._dispatch("slack", "C1", "And again"))
    assert posted == ["Q3 burn trending high\n\n_Ava · AI assistant_", "And again"]


# ── replies sent as a person ──────────────────────────────────────────────────


def test_each_person_starts_from_the_install_and_can_change_theirs(monkeypatch: pytest.MonkeyPatch) -> None:
    start = owner_disclosure.get(7)
    assert start.handle_it is True and start.approved_sends is False
    owner_disclosure.set_(7, approved_sends=True, updated_by="t")
    assert owner_disclosure.get(7).approved_sends is True
    owner_disclosure.set_(8, handle_it=False, updated_by="t")
    _env(monkeypatch, AI_DISCLOSURE_HANDLE_IT="false", AI_DISCLOSURE_APPROVED_SENDS="true")
    assert owner_disclosure.get(9) == owner_disclosure.Disclosure(9, handle_it=False, approved_sends=True)
    assert owner_disclosure.get(8).handle_it is False  # their own choice stays theirs
    # A switch they never named still follows the install.
    assert owner_disclosure.get(8).approved_sends is True
    _env(monkeypatch, AI_DISCLOSURE_HANDLE_IT="true")
    assert owner_disclosure.get(7).handle_it is True


def test_sign_adds_the_line_by_the_kind_of_send(monkeypatch: pytest.MonkeyPatch) -> None:
    line = owner_disclosure.LINE
    assert owner_disclosure.sign(7, "Thanks,\nOlivia", on_its_own=True) == f"Thanks,\nOlivia\n\n{line}"
    assert owner_disclosure.sign(7, "Thanks,\nOlivia", on_its_own=False) == "Thanks,\nOlivia"
    owner_disclosure.set_(7, approved_sends=True, updated_by="t")
    assert owner_disclosure.sign(7, "Thanks", on_its_own=False).endswith(line)
    assert owner_disclosure.sign(7, f"Thanks\n\n{line}", on_its_own=False).count(line) == 1
    _env(monkeypatch, AI_DISCLOSURE="false")
    assert owner_disclosure.sign(7, "Thanks", on_its_own=True) == "Thanks"


def test_the_sentence_inside_the_text_doesnt_stand_for_the_line() -> None:
    """Only a closing line counts as already there, so words a model wrote
    can't leave the line off a send nobody reads."""
    line = owner_disclosure.LINE
    body = f'I never say "{line}" myself.\n\nThanks,\nOlivia'
    signed = owner_disclosure.sign(7, body, on_its_own=True)
    assert signed == f"{body}\n\n{line}"
    assert owner_disclosure.sign(7, f"{signed}\n", on_its_own=True) == f"{signed}\n"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def status(email: str | None, *, gmail: Any = None) -> str:
        return "connected"

    monkeypatch.setattr(route, "gmail_status", status)
    monkeypatch.setenv("OE_LOCAL_LOGIN", "1")
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    app = FastAPI()
    app.include_router(route.router)
    return TestClient(app)


def test_the_route_shows_and_changes_the_callers_own_switches(client: TestClient) -> None:
    body = client.get("/delegation", headers=HEADERS).json()
    assert body["disclosure"] == {
        "enabled": True, "handle_it": True, "approved_sends": False, "line": owner_disclosure.LINE,
    }
    body = client.put("/delegation/disclosure", json={"handle_it": False}, headers=HEADERS).json()
    assert body["disclosure"]["handle_it"] is False
    principal = people_store.find_principal_person()
    assert principal is not None and principal.id is not None
    assert owner_disclosure.get(principal.id).handle_it is False
    assert client.put("/delegation/disclosure", json={"other": True}, headers=HEADERS).status_code == 422


def test_turning_one_off_needs_a_caller_the_api_can_vouch_for(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OE_LOCAL_LOGIN", raising=False)
    resp = client.put("/delegation/disclosure", json={"handle_it": False}, headers=HEADERS)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "caller_signing_required"
    resp = client.put("/delegation/disclosure", json={"approved_sends": True}, headers=HEADERS)
    assert resp.status_code == 200 and resp.json()["disclosure"]["approved_sends"] is True


def test_respelled_outlook_mail_keys_are_checked_or_refused() -> None:
    send, send_n = "microsoft_365__send-mail", "microsoft_365__send_mail"
    reply, reply_n = "microsoft_365__reply-mail-message", "microsoft_365__reply_mail_message"
    hidden = "Hello<!-- "
    lower = {"body": {"message": {"toRecipients": [], "body": {"contentType": "HTML", "content": hidden}}}}
    assert isinstance(_with_disclosure(send, send_n, lower), str)
    capital = {"Body": {"Message": {"toRecipients": [], "Body": {"ContentType": "html", "Content": hidden}}}}
    assert isinstance(_with_disclosure(send, send_n, capital), str)
    assert isinstance(_with_disclosure(reply, reply_n, {"messageId": "m1", "body": {"comment": hidden}}), str)
    twice = {"body": {"Comment": "Hi", "comment": "Hi"}}
    assert "more than one spelling" in _with_disclosure(reply, reply_n, twice)
    fine = _with_disclosure(reply, reply_n, {"messageId": "m1", "body": {"comment": "<p>Sounds good.</p>"}})
    assert isinstance(fine, dict) and fine["body"]["comment"].endswith("</span></p>")


def test_the_size_limit_counts_every_spelling_together() -> None:
    tool, normal = "microsoft_365__create-calendar-event", "microsoft_365__create_calendar_event"
    piece = "<p>" + "a" * 60000 + "</p>"
    event = {"body": {"body": {"contentType": "HTML", "content": piece, "Content": piece}}}
    assert "90 KB" in _with_invite_line(tool, normal, event)
    google = "google_workspace__manage_event"
    text = "a" * 60000
    assert "90 KB" in _with_invite_line(google, google, {"action": "create", "description": text, "Description": text})


@pytest.mark.parametrize("cc_key", ["CcRecipients", "ccrecipients", "cc_recipients"])
def test_a_respelled_recipient_list_still_counts_for_the_line(cc_key: str) -> None:
    message = {
        "body": {"contentType": "Text", "content": "Plan attached."},
        "toRecipients": [{"emailAddress": {"address": OWNER}}],
        cc_key: [{"EmailAddress": {"Address": "joe@x.example"}}],
    }
    out = _with_disclosure("microsoft_365__send-mail", "microsoft_365__send_mail", {"body": {"Message": message}})
    assert out["body"]["Message"]["body"]["content"].endswith(disclosure.mail_line())
    only_owner = {**message, cc_key: []}
    out = _with_disclosure("microsoft_365__send-mail", "microsoft_365__send_mail", {"body": {"Message": only_owner}})
    assert out["body"]["Message"]["body"]["content"] == "Plan attached."


@pytest.mark.parametrize("kind", ["1", " html ", "HTML5", None])
def test_outlook_mail_gets_a_content_type_graph_documents(kind: Any) -> None:
    message = {"body": {"contentType": kind, "content": "<p>Hi</p>"}, "toRecipients": [{"emailAddress": {"address": "joe@x.example"}}]}
    out = _with_disclosure("microsoft_365__send-mail", "microsoft_365__send_mail", {"body": {"Message": message}})
    assert out["body"]["Message"]["body"]["contentType"] == "Text"
