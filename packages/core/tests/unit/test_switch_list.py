"""Every new feature ships switched off, and its switch is read on the server.

The rule: a feature merges with a switch that is off on every install. The
switch is read where the server takes the request, runs the tool, the job or
the loop, not only in the web app, and a missing value reads as off.

What this checks, item by item (``_switch_surfaces`` lists them from the
code: routes, chat tools, the MCP server's tools, scheduled kinds, the
lifespan's loops, the scheduler's sweeps and the web app's pages):

- an item that wasn't there before the rule (``switch_baseline.json``) is in
  ``FEATURES``, with its switch, and every baseline item is still there (a
  removed one leaves the baseline, so its name can't come back unswitched);
- an item that only shows or stops what a feature did (``UNDO``) needs
  no switch, so it works while the feature is off;
- each switch in ``FEATURES`` is off by default, or is one of the named
  default-on settings (``ACCEPTED_ON``, ``TIGHTENERS``);
- the only bool settings that default to on are those named ones;
- each item reaches its gate from its server entry, and the gate reads the
  switch (``NOT_AT_ENTRY`` names the ones that don't yet, until fixed);
- a bool setting reads every spelling the same way: missing or empty is its
  default, an invalid value stops the API; the switches read straight from
  the environment are off unless set as their reader says.

To add a feature: give it a setting that defaults off, read it on the way in
(a route, the tool's handler or ``offered``, the job's run, the loop's
start, the sweep), and add it to ``FEATURES``. A page needs a route or tool in the same
entry. ``switch_baseline.json`` is the state before the rule and never grows.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from openexecutive.config import Settings
from tests.unit import _switch_surfaces as surfaces

BASELINE = Path(__file__).with_name("switch_baseline.json")
# The baseline is the state on the day the rule began: it only ever loses
# lines, through a change that removes the item. Raising this is a change
# to the rule, not to a feature.
BASELINE_SHA256 = "ea63bf41590c7a47d0ec5c27875480c5a005953b990d2b4bab1e3c46c598778f"
# How many calls deep a gate may sit below an item's entry.
DEPTH = 3

# The bool settings that defaulted on before the rule, kept on as the
# product's existing behaviour: every other feature ships off. A deployment
# that wants one off sets it in its environment.
ACCEPTED_ON = frozenset({
    "ALERT_REVIEW_ENABLED",
    "ATTUNEMENT_ASSIGN_NOTIFY_ENABLED",
    "ATTUNEMENT_ENABLED",
    "ATTUNEMENT_OPEN_LOOPS_ENABLED",
    "ATTUNEMENT_STYLE_ENABLED",
    "CALENDAR_MEET_LINKS_ENABLED",
    "CALENDAR_POST_MEETING_FOLLOWUP_ENABLED",
    "CHAT_REPLAY_ENABLED",
    "CHAT_REVIEW_ENABLED",
    "CHAT_SCRIPTS",
    "ENABLE_WEB_SEARCH",
    "EXTERNAL_MONITOR_ENABLED",
    "EXTERNAL_MONITOR_ENRICHMENT_ENABLED",
    "EXTERNAL_MONITOR_QUERY_ENABLED",
    "NUDGE_SCAN_ENABLED",
    "OPENROUTER_CATALOG_ENABLED",
    "PDF_OCR_ENABLED",
    "PYTHON_JOBS_ENABLED",
    "SAVED_TOOLS_ENABLED",
    "SHARE_LINKS_ENABLED",
    "UPDATE_CHECK_ENABLED",
    "VALUE_SUMMARY_MONTHLY_ENABLED",
    "WATCHLIST_RESEARCH_ENABLED",
    "WORKED_OUT_ENABLED",
    "WORKFLOW_STEP_SCRIPTS",
})
# Default-on bools that tighten what happens, or run the core briefs: named
# exceptions to "ships off".
TIGHTENERS = frozenset({
    "AI_DISCLOSURE",
    "AI_DISCLOSURE_HANDLE_IT",
    "CLAIM_CHECK_ENABLED",
    "CONFLUENCE_SYNC_SKIP_RESTRICTED",
    "DISCORD_THREAD_RESPONSE_GATE_ENABLED",
    "ENABLE_CACHING",
    "GROUNDING_CITATIONS",
    "OUTBOUND_RESPECT_QUIET_HOURS",
    "PRINCIPAL_BRIEF_SUPPRESS_UNCHANGED",
    "SCHEDULER_ENABLED",
})
# Switches read straight from the environment, outside the settings; each
# is in test_environment_switches_are_off_unless_set.
ENV_SWITCHES = frozenset({"OE_FIXTURES_ENABLED"})
# A mode's value that means off.
MODE_OFF = {"ERPNEXT_FILES": "off", "ERPNEXT_PROMISES": "off", "MEETING_BRIEF": "off"}


@dataclass(frozen=True)
class Feature:
    # The setting (or environment variable) that turns it on; several when
    # any one of them does, each for its own part.
    switch: tuple[str, ...]
    # Where the switch is read: "path/under/openexecutive.py::name". Each item
    # reaches the name from its entry; when the name is a function, it reads
    # the switch.
    gate: str
    # The items it covers, as _switch_surfaces names them (globs allowed).
    items: tuple[str, ...]
    # Set when the gate is applied in one place for every item, rather than
    # on each item's way in: that function mentions the gate.
    at: str | None = None


FEATURES: dict[str, Feature] = {
    # Mounted only when on (api/main.py create_app).
    "fixtures": Feature(
        ("OE_FIXTURES_ENABLED",), "utils/deployment.py::fixtures_enabled",
        ("route:* /fixtures*",), at="api/main.py::create_app",
    ),
    "drive sync": Feature(
        ("DRIVE_SYNC_ENABLED",), "", ("kind:drive_sync_scan",),
    ),
    "onedrive sync": Feature(
        ("ONEDRIVE_SYNC_ENABLED",), "",
        ("kind:onedrive_sync_scan",),
    ),
    "notion sync": Feature(
        ("NOTION_SYNC_ENABLED",), "", ("kind:notion_sync_scan",),
    ),
    "confluence sync": Feature(
        ("CONFLUENCE_SYNC_ENABLED",), "",
        ("kind:confluence_sync_scan",),
    ),
    "sync now": Feature(
        ("DRIVE_SYNC_ENABLED", "ONEDRIVE_SYNC_ENABLED", "NOTION_SYNC_ENABLED"),
        "", ("route:POST /documents/sources/{source}/sync",),
    ),
    "directory sync": Feature(
        ("DIRECTORY_SYNC_ENABLED",), "",
        (
            "kind:directory_sync_scan", "route:GET /people/directory", "route:POST /auth/directory-admit",
            "route:POST /people/{person_id}/directory-link",
        ),
    ),
    "directory profiles": Feature(
        ("DIRECTORY_PROFILES_ENABLED",), "", ("route:GET /people/{person_id}/profile",),
    ),
    "share links": Feature(
        ("SHARE_LINKS_ENABLED",), "",
        ("route:POST /artifacts/{composite_id}/share", "route:GET /shared-documents/{key}"),
    ),
    "python jobs": Feature(("PYTHON_JOBS_ENABLED",), "", ("tool:run_python_job",)),
    "update check": Feature(("UPDATE_CHECK_ENABLED",), "", ("route:GET /version",)),
    "meeting brief": Feature(
        ("MEETING_BRIEF",), "", ("route:* /today/meetings/*", "page:/briefing/prepare/[ref]"),
    ),
    "erpnext drafts": Feature(
        ("ERPNEXT_DRAFTS_ENABLED",), "integrations/erpnext_drafts.py::drafts_on",
        (
            "tool:propose_erpnext_draft", "route:GET /erpnext/drafts", "route:GET /erpnext/alert-drafts",
            "route:POST /erpnext/alert-drafts/{alert_id}",
        ),
    ),
    "erpnext watch jobs": Feature(
        ("ERPNEXT_WATCH_JOBS_ENABLED",), "watch/settings.py::master_on",
        ("route:GET /watch/jobs", "route:POST /watch/jobs/{job_id}/run", "sweep:run-watch-jobs"),
    ),
    "erpnext panel": Feature(
        ("ERPNEXT_PANEL_PUBLIC_KEYS",), "integrations/erpnext_panel.py::panel_keys",
        ("route:POST /webhook/erpnext/*",),
    ),
    "erpnext change notices": Feature(
        ("ERPNEXT_CHANGE_NOTICES",), "", ("route:POST /webhook/erpnext/changes",),
    ),
    "erpnext a2a": Feature(
        ("ERPNEXT_A2A_SUPPLIERS",), "",
        ("route:POST /a2a/suppliers", "route:GET /.well-known/agent-card.json"),
    ),
    "erpnext promises": Feature(
        ("ERPNEXT_PROMISES",), "integrations/erpnext_promises.py::covers",
        (
            "tool:propose_promise", "tool:list_promises", "route:POST /promises/record",
            "route:POST /promises/check", "route:POST /promises/{promise_id}/*",
        ),
    ),
    "erpnext metrics": Feature(
        ("ERPNEXT_BRIEF_COMPANY",), "",
        ("tool:schedule_erp_metric", "tool:cancel_erp_metric", "kind:erpnext_metric"),
    ),
    "erpnext who decides": Feature(("ERPNEXT_ROLE_READS",), "", ("tool:who_decides_in_erp",)),
    "erpnext record documents": Feature(("ERPNEXT_RECORD_TAGS",), "", ("tool:documents_about",)),
    "erpnext files": Feature(("ERPNEXT_FILES",), "", ("tool:erp_file",)),
    "erpnext party story": Feature(
        ("ERPNEXT_PARTY_STORY",), "orchestrator/party_story.py::story_on", ("tool:my_dealings_with",),
        at="orchestrator/executive.py::Executive._stream_agent_loop",
    ),
    # Extension tools are offered only when OPENEXECUTIVE_EXTENSIONS lists
    # their module (orchestrator/extensions.py load).
    "extensions": Feature(
        ("OPENEXECUTIVE_EXTENSIONS",), "",
        (
            "tool:propose_erpnext_draft", "tool:propose_erpnext_rule", "tool:propose_promise",
            "tool:list_promises", "tool:who_decides_in_erp", "tool:schedule_erp_metric",
            "tool:cancel_erp_metric",
        ),
        at="orchestrator/extensions.py::load",
    ),
    "telegram": Feature(("TELEGRAM_BOT_TOKEN",), "", ("route:POST /webhook/telegram",)),
    "google chat": Feature(("GOOGLE_CHAT_PROJECT_NUMBER",), "", ("route:POST /webhook/google-chat",)),
    "slack": Feature(
        ("SLACK_BOT_TOKEN",), "integrations/slack_events.py::_listener",
        ("route:POST /webhook/slack", "loop:connect_async"),
    ),
    "discord": Feature(("DISCORD_BOT_TOKEN",), "", ("loop:discord_bot.start",)),
    "scheduler": Feature(("SCHEDULER_ENABLED",), "", ("loop:run_scheduler",)),
    "openrouter catalog": Feature(("OPENROUTER_ENABLED",), "", ("loop:run_catalog_refresher",)),
    "mcp gateway": Feature(("MCP_ENABLED",), "", ("loop:_start_mcp_gateway",)),
    "nudge scan": Feature(("NUDGE_SCAN_ENABLED",), "", ("kind:nudge_scan",)),
    "alert review": Feature(
        ("ALERT_REVIEW_ENABLED",), "alerts/review.py::ReviewSettings.load", ("kind:alert_review_scan",),
    ),
    "client rotation": Feature(("CLIENT_ROTATION_ENABLED",), "", ("kind:client_rotation",)),
    "external monitor": Feature(("EXTERNAL_MONITOR_ENABLED",), "", ("kind:external_monitor_scan",)),
    "watchlist research": Feature(("WATCHLIST_RESEARCH_ENABLED",), "", ("kind:watchlist_research_scan",)),
    "chat replay": Feature(("CHAT_REPLAY_ENABLED",), "", ("kind:chat_replay",)),
    "chat review": Feature(("CHAT_REVIEW_ENABLED",), "", ("kind:chat_review",)),
}

# Items whose switch is read only where the item is first set up, not on its
# way in. Each is a finding with its fix to come; a fix removes the line.
NOT_AT_ENTRY: dict[str, str] = {
    "kind:nudge_scan": "seeded only while on (api/main.py lifespan); a seeded row runs and chains its next one after the switch goes off",
    "kind:external_monitor_scan": "as kind:nudge_scan",
    "kind:watchlist_research_scan": "as kind:nudge_scan",
}

# Items that only show or stop what a feature already did. They take no
# switch of their own and work while the feature's is off, so what it left
# behind can still be found, checked and stopped.
UNDO: dict[str, str] = {
    "route:GET /erpnext/drafts/oversight": "erpnext drafts: the record of every past draft card and its outcome",
    "route:GET /artifact-shares": "share links: every live link, so the principal can stop any of them",
    "page:/artifacts/links": "share links: the page of that list",
}

# Features with no switch, known since the inventory: each needs a decision.
GAPS: dict[str, str] = {
    "route:* /workflows*": "workflows and the designer: caller only",
    "route:* /workflow-offers*": "offers to make a workflow: caller only",
    "route:* /clients*": "client accounts: caller only",
    "route:* /watchlist*": "the watchlist: caller only",
    "route:* /evals*": "running eval scenarios: principal only, spends model calls",
    "route:* /party-links*": "People and ERPNext party links: caller only",
    "route:* /people/{person_id}/party-link": "as /party-links",
    "route:* /erp-files*": "files saved from ERPNext reads: caller only",
    "route:* /memories/worked-out*": "worked-out answers: caller only",
    "loop:run_resumer": "the workflow resumer",
    "loop:_reconcile_company_docs": "the company documents' reconcile at start",
    "kind:principal_brief_morning": "only SCHEDULER_ENABLED turns it off",
    "kind:principal_brief_eod": "only SCHEDULER_ENABLED turns it off",
    "kind:executive_reflection": "only SCHEDULER_ENABLED turns it off",
    "kind:goal_review": "only SCHEDULER_ENABLED turns it off",
    "kind:principal_weekly_review": "only SCHEDULER_ENABLED turns it off",
}


def _env_names() -> dict[str, str]:
    """Each setting's environment name -> its field."""
    return {(f.alias or name.upper()): name for name, f in Settings.model_fields.items()}


ENV = _env_names()
BOOLS = sorted(env for env, name in ENV.items() if Settings.model_fields[name].annotation is bool)


def _default(env: str) -> Any:
    return Settings.model_fields[ENV[env]].get_default(call_default_factory=True)


def _glob(pattern: str) -> re.Pattern[str]:
    """``*`` matches anything; every other character is itself (a page's
    ``[ref]`` included)."""
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")) + r"\Z")


def _matches(pattern: str, names: Any) -> list[str]:
    glob = _glob(pattern)
    return [n for n in names if glob.match(n)]


@pytest.fixture(scope="module")
def live() -> Iterator[tuple[surfaces.Code, dict[str, surfaces.Entry]]]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OE_FIXTURES_ENABLED", "1")
        mp.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
        code = surfaces.Code()
        yield code, surfaces.everything(code)


@pytest.fixture(scope="module")
def baseline() -> set[str]:
    return set(json.loads(BASELINE.read_text(encoding="utf-8")))


def test_the_baseline_is_the_one_the_rule_began_with() -> None:
    assert hashlib.sha256(BASELINE.read_bytes()).hexdigest() == BASELINE_SHA256, (
        "switch_baseline.json changed. It is what was there before the rule and never "
        "grows: a new item goes in FEATURES with its switch."
    )


def test_every_new_item_has_a_switch(live: Any, baseline: set[str]) -> None:
    _, items = live
    featured = {i for f in FEATURES.values() for p in f.items for i in _matches(p, items)}
    new = sorted(set(items) - baseline - featured - set(UNDO))
    assert not new, (
        f"New without a switch: {new}. Give each a setting that defaults off, read it on "
        "the way in, and add it to FEATURES."
    )


def test_every_baseline_item_is_still_there(live: Any, baseline: set[str]) -> None:
    _, items = live
    gone = sorted(baseline - set(items))
    assert not gone, (
        f"Gone from the code but still in switch_baseline.json: {gone}. Remove those "
        "lines and update BASELINE_SHA256, so a later item under the same name needs a "
        "switch."
    )


def test_every_listed_item_is_still_there(live: Any) -> None:
    _, items = live
    listed = [p for f in FEATURES.values() for p in f.items]
    listed += [*GAPS, *NOT_AT_ENTRY, *UNDO]
    assert not [p for p in listed if not _matches(p, items)]


def test_no_undo_item_is_a_switched_feature() -> None:
    featured = [p for f in FEATURES.values() for p in f.items]
    assert not [u for u in UNDO if any(_glob(p).match(u) for p in featured)]


def test_no_gap_has_a_switch_yet() -> None:
    featured = [p for f in FEATURES.values() for p in f.items]
    assert not [g for g in GAPS if any(_glob(g).match(p) or _glob(p).match(g) for p in featured)]


@pytest.mark.parametrize("name", sorted(FEATURES))
def test_each_switch_is_off_by_default(name: str) -> None:
    for switch in FEATURES[name].switch:
        if switch in ACCEPTED_ON or switch in TIGHTENERS:
            continue
        if switch in ENV_SWITCHES:
            continue
        assert switch in ENV, f"{name}: {switch} is neither a setting nor in ENV_SWITCHES"
        default = _default(switch)
        assert default in (False, None, "", [], {}, ()) or default == MODE_OFF.get(switch), (
            f"{name}: {switch} defaults to {default!r}; a feature ships off."
        )


def test_the_only_default_on_bools_are_the_named_ones() -> None:
    on = {env for env in BOOLS if _default(env) is True}
    assert on - ACCEPTED_ON - TIGHTENERS == set(), "a new bool that defaults on: features ship off"
    assert (ACCEPTED_ON | TIGHTENERS) - on == set(), "named as default-on but isn't: drop it from the list"
    assert not ACCEPTED_ON & TIGHTENERS


def _gate_name(feature: Feature) -> str:
    return feature.gate.rsplit("::", 1)[-1].rsplit(".", 1)[-1] if feature.gate else ""


def _reads(feature: Feature) -> set[str]:
    """The names that mean the switch was read: the setting's field, the
    environment name, and the gate's own name."""
    names = {ENV.get(s, s) for s in feature.switch} | set(feature.switch)
    return names | ({_gate_name(feature)} if feature.gate else set())


@pytest.mark.parametrize("name", sorted(f for f in FEATURES if FEATURES[f].gate))
def test_each_gate_reads_its_switch(name: str, live: Any) -> None:
    code, _ = live
    feature = FEATURES[name]
    node = code.by_key.get(feature.gate)
    if node is None:
        rel, gate = feature.gate.split("::")
        assert gate in code.names(code.trees[rel]), f"{name}: no {feature.gate}"
        return
    switches = {ENV.get(s, s) for s in feature.switch} | set(feature.switch)
    assert code.within([node], 2) & switches, f"{name}: {feature.gate} never reads {feature.switch}"


@pytest.mark.parametrize("name", sorted(FEATURES))
def test_each_item_reads_its_switch_on_the_way_in(name: str, live: Any) -> None:
    code, items = live
    feature = FEATURES[name]
    wanted = _reads(feature)
    if feature.at is not None:
        assert feature.at in code.by_key, f"{name}: no {feature.at}"
        assert code.within([code.by_key[feature.at]], 1) & wanted, f"{name}: {feature.at} doesn't read it"
        return
    missing, fixed = [], []
    for pattern in feature.items:
        for item in _matches(pattern, items):
            if item.startswith("page:"):  # test_every_page_has_a_server_entry
                continue
            entry = items[item]
            seen = code.within(entry.functions, DEPTH) | {n for g in entry.guards for n in code.names(g)}
            if item in NOT_AT_ENTRY:
                if seen & wanted:
                    fixed.append(item)
            elif not seen & wanted:
                missing.append(item)
    assert not missing, f"{name}: these don't read {feature.switch} on the way in: {missing}"
    assert not fixed, f"{name}: fixed, so drop them from NOT_AT_ENTRY: {fixed}"


def test_every_page_has_a_server_entry() -> None:
    for name, feature in FEATURES.items():
        if any(p.startswith("page:") for p in feature.items):
            assert any(not p.startswith("page:") for p in feature.items), (
                f"{name}: a page's switch is read by the server behind it; list that too"
            )


def test_the_fixtures_routes_are_mounted_only_when_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.main import create_app

    monkeypatch.delenv("OE_FIXTURES_ENABLED", raising=False)
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    assert not [r for r in create_app().routes if getattr(r, "path", "").startswith("/fixtures")]


ON = ["1", "true", "TRUE", "yes", "on", "y", "t"]
OFF = ["0", "false", "False", "no", "off", "n", "f"]
INVALID = ["maybe", "2", "enabled"]
# Bools with a reader of their own: on only for these, anything else off
# (the API still starts).
OWN_READER = {"SHARE_LINKS_ENABLED": {"1", "true", "yes", "on"}}
# Bools that stop the API when turned on without the settings they need: on,
# they fail at start and name themselves, so they never run half set up.
NEEDS_PARTNERS = frozenset({
    "CONFLUENCE_SYNC_ENABLED", "DIRECTORY_SYNC_ENABLED", "DRIVE_SYNC_ENABLED", "HONCHO_ENABLED",
    "LOCAL_MODELS_ENABLED", "NOTION_SYNC_ENABLED", "ONEDRIVE_SYNC_ENABLED", "OPENROUTER_ENABLED",
})


def _read(env: str) -> Any:
    return getattr(Settings(_env_file=None), ENV[env])  # type: ignore[call-arg]


@pytest.mark.parametrize("env", BOOLS)
def test_each_bool_reads_every_spelling(env: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(env, raising=False)
    default = _default(env)
    assert _read(env) is default, "missing takes the default"
    monkeypatch.setenv(env, "")
    assert _read(env) is default, "empty takes the default"
    for value in OFF:
        monkeypatch.setenv(env, value)
        assert _read(env) is False, value
    if env in OWN_READER:
        for value in [*ON, *INVALID]:
            monkeypatch.setenv(env, value)
            assert _read(env) is (value.lower() in OWN_READER[env]), value
        return
    for value in ON:
        monkeypatch.setenv(env, value)
        if env in NEEDS_PARTNERS:
            with pytest.raises(ValidationError, match=env):
                _read(env)
        else:
            assert _read(env) is True, value
    for value in INVALID:
        monkeypatch.setenv(env, value)
        with pytest.raises(ValidationError):
            _read(env)


def test_the_partner_list_is_current() -> None:
    assert set(BOOLS) >= NEEDS_PARTNERS | set(OWN_READER)


def test_an_invalid_bool_stops_the_api(monkeypatch: pytest.MonkeyPatch, live: Any) -> None:
    """The lifespan reads the settings before it starts anything, and an
    invalid bool fails that read."""
    from openexecutive.config import get_settings

    code, _ = live
    monkeypatch.setenv("SCHEDULER_ENABLED", "maybe")
    with pytest.raises(ValidationError):
        get_settings()
    lifespan = next(n for n in code.trees["api/main.py"].body if getattr(n, "name", "") == "lifespan")
    first = next(n for n in lifespan.body if "get_settings" in code.names(n) or "create_task" in code.names(n))
    assert "get_settings" in code.names(first), "the lifespan starts something before it reads the settings"


@pytest.mark.parametrize(
    ("reader", "env", "on", "off"),
    [
        ("fixtures_enabled", "OE_FIXTURES_ENABLED", ["1", "true", "YES", "on"], ["", "0", "no", "maybe", "2"]),
        ("is_local_login", "OE_LOCAL_LOGIN", ["1"], ["", "0", "true", "yes", "maybe"]),
    ],
)
def test_environment_switches_are_off_unless_set(
    reader: str, env: str, on: list[str], off: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.utils import deployment

    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    monkeypatch.delenv(env, raising=False)
    assert getattr(deployment, reader)() is False
    for value in on:
        monkeypatch.setenv(env, value)
        assert getattr(deployment, reader)() is True, value
        monkeypatch.setenv("OE_PUBLIC_DEPLOYMENT", "1")
        assert getattr(deployment, reader)() is False, "never on a public deployment"
        monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT")
    for value in off:
        monkeypatch.setenv(env, value)
        assert getattr(deployment, reader)() is False, value


def test_public_deployment_reads_an_unknown_value_as_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tightener: a typo makes the install stricter, never looser."""
    from openexecutive.utils.deployment import is_public_deployment

    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    assert is_public_deployment() is False
    for value in ("", "0", "false", "no", "off", " Off "):
        monkeypatch.setenv("OE_PUBLIC_DEPLOYMENT", value)
        assert is_public_deployment() is False, value
    for value in ("1", "true", "maybe", "flase"):
        monkeypatch.setenv("OE_PUBLIC_DEPLOYMENT", value)
        assert is_public_deployment() is True, value
