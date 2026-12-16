"""The built-in scenarios under the demo's old names or its new ones (evals.demo_names)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from openexecutive.evals import demo_names, scenarios
from openexecutive.evals.demo_names import (
    ENV_VAR,
    RENAMES,
    SHORT_FORMS,
    demo_names_side,
    renamed_text,
    with_demo_names,
)


@pytest.fixture(autouse=True)
def _no_side_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_VAR, raising=False)


def _raw_builtins() -> dict[str, dict]:
    out = {}
    for path in sorted(scenarios._scenarios_dir().glob("*.yaml")):
        s = yaml.safe_load(path.read_text(encoding="utf-8"))
        out[s["id"]] = s
    return out


# --------------------------------------------------------------------------- #
# The rename
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(("old", "new"), RENAMES)
def test_every_full_name_is_renamed(old: str, new: str) -> None:
    assert renamed_text(f"Ask {old} today.") == f"Ask {new} today."


def test_a_full_name_wins_over_its_short_form() -> None:
    text = "Kessler Elektrotechnik GmbH, Jonas Kessler and the Kessler payable"
    assert renamed_text(text) == "Quarvel Elektrotechnik GmbH, Jonas Quarvel and the Quarvel payable"


def test_short_forms_and_possessives_are_renamed() -> None:
    text = "Metro Transit owes $4,700; Lakeside's visits; the Keystone job; Brightline and Riverbend"
    assert renamed_text(text) == (
        "Corlington Transit owes $4,700; Wrenmoor's visits; the Torvane job; Tarrowby and Lindqvale"
    )


def test_names_that_stay_are_kept() -> None:
    # Rachel Dunmore is the demo's own persona; Northgate Supply is a company
    # of the scenarios' own; a bare Allegheny could be either of two.
    text = "Rachel Dunmore, Northgate Supply and Allegheny"
    assert renamed_text(text) == text


def test_a_bare_metro_is_metro_transit_works() -> None:
    text = "What if Metro pays late? And Metro alone? Raise Metro's limit. Metro Accounts wrote."
    assert renamed_text(text) == (
        "What if Corlington pays late? And Corlington alone? Raise Corlington's limit. Corlington Accounts wrote."
    )
    # Ids and stub domains in lower case stay as written.
    assert renamed_text("t-metro-107, ana.ruiz@metro.example, Metropolis") == (
        "t-metro-107, ana.ruiz@metro.example, Metropolis"
    )
    assert demo_names.renamed_key("moves_metros_open_invoices") == "moves_corlingtons_open_invoices"
    assert demo_names.renamed_key("gives_what_metro_owes") == "gives_what_corlington_owes"


def test_a_bare_northgate_is_the_property_manager() -> None:
    text = "back orders: Pinecrest and Northgate for 16A breakers; Northgate's quote"
    assert renamed_text(text) == "back orders: Pinecrest and Brandmoor for 16A breakers; Brandmoor's quote"


@pytest.mark.parametrize(("old", "new"), demo_names.DOMAINS)
def test_every_domain_is_renamed(old: str, new: str) -> None:
    text = f"Sam Lee <sam@{old}.example>, https://www.{old}.example/procurement, ann.lee@{old}.example.com"
    assert renamed_text(text) == (
        f"Sam Lee <sam@{new}.example>, https://www.{new}.example/procurement, ann.lee@{new}.example.com"
    )


def test_only_whole_words_are_renamed() -> None:
    text = "Lakesider, Kesslers, pre-Keystone, metrotransit.examples, xmetrotransit.example, metrotransit"
    assert renamed_text(text) == text


def test_new_names_hold_no_old_name() -> None:
    # Renaming twice changes nothing, so a renamed scenario can't drift.
    for _, new in (*RENAMES, *SHORT_FORMS):
        assert renamed_text(new) == new
    for _, new in demo_names.DOMAINS:
        assert renamed_text(f"{new}.example") == f"{new}.example"


def test_a_scenario_keeps_its_keys_and_id() -> None:
    scenario = {
        "id": "lakeside_001",
        "query": "When does Lakeside Hospital Trust's contract end?",
        "page": {"filters": [["party_name", "=", "Lakeside Hospital Trust"]]},
        "quality_criteria": {"names_lakeside_hospital_trusts_order": True, "is_short": True},
        "forbidden_reply_words": ["Metro Transit Works"],
        "turns": 2,
    }
    out = with_demo_names(scenario, "new")
    assert out["id"] == "lakeside_001"
    assert out["query"] == "When does Wrenmoor Hospital Trust's contract end?"
    assert out["page"] == {"filters": [["party_name", "=", "Wrenmoor Hospital Trust"]]}
    assert out["quality_criteria"] == {"names_wrenmoor_hospital_trusts_order": True, "is_short": True}
    assert out["forbidden_reply_words"] == ["Corlington Transit Works"]
    assert out["turns"] == 2
    # The original is untouched.
    assert scenario["query"].startswith("When does Lakeside")


@pytest.mark.parametrize(
    ("key", "renamed"),
    [
        ("totals_brightlines_46_hours_at_95_as_4370", "totals_tarrowbys_46_hours_at_95_as_4370"),
        ("finds_kesslers_invoice_matches_its_order", "finds_quarvels_invoice_matches_its_order"),
        ("ranks_metro_transit_works_first", "ranks_corlington_transit_works_first"),
        ("names_lakeside_hospital_trusts_order", "names_wrenmoor_hospital_trusts_order"),
        ("quote_for_lakeside", "quote_for_wrenmoor"),
        ("notices_riverbend_is_unusually_late", "notices_lindqvale_is_unusually_late"),
        ("names_rachel_dunmore_as_deciding_on_credit", "names_rachel_dunmore_as_deciding_on_credit"),
        ("asks_northgate_supply_first", "asks_northgate_supply_first"),
        ("the_lakesider_view", "the_lakesider_view"),
    ],
)
def test_a_criterion_naming_a_party_is_renamed(key: str, renamed: str) -> None:
    assert demo_names.renamed_key(key) == renamed


def test_old_side_returns_the_scenario_as_it_is() -> None:
    scenario = {"id": "x", "query": "Metro Transit Works"}
    assert with_demo_names(scenario, "old") is scenario


# --------------------------------------------------------------------------- #
# Which side
# --------------------------------------------------------------------------- #

def _docs(tmp_path: Path, text: str) -> Path:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "company_overview.md").write_text(text, encoding="utf-8")
    return docs


def test_side_is_new_when_the_demo_documents_use_new_names(tmp_path: Path) -> None:
    docs = _docs(tmp_path, "Our largest customer is Corlington Transit Works.")
    assert demo_names_side(docs) == "new"


def test_side_is_old_when_the_demo_documents_use_old_names(tmp_path: Path) -> None:
    docs = _docs(tmp_path, "Our largest customer is Metro Transit Works.")
    assert demo_names_side(docs) == "old"


def test_side_is_old_without_documents(tmp_path: Path) -> None:
    assert demo_names_side(tmp_path / "missing") == "old"


def test_a_linked_document_is_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("Corlington Transit Works", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    try:
        (docs / "linked.md").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    assert demo_names_side(docs) == "old"


@pytest.mark.parametrize("side", ["old", "new", "NEW "])
def test_the_setting_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    docs = _docs(tmp_path, "Corlington Transit Works" if side.strip().lower() == "old" else "Metro Transit Works")
    monkeypatch.setenv(ENV_VAR, side)
    assert demo_names_side(docs) == side.strip().lower()


def test_an_unknown_setting_reads_the_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_VAR, "renamed")
    assert demo_names_side(_docs(tmp_path, "Corlington Transit Works")) == "new"


def test_auto_reads_the_company_documents_beside_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docs(tmp_path, "Wrenmoor Hospital Trust renews in May.")
    monkeypatch.setattr(demo_names, "_docs_dir", lambda: tmp_path / "docs")
    monkeypatch.setenv(ENV_VAR, "auto")
    assert demo_names_side() == "new"


# --------------------------------------------------------------------------- #
# The built-in scenarios
# --------------------------------------------------------------------------- #

def test_built_ins_load_as_written_under_old_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_VAR, "old")
    raw = _raw_builtins()["erpnext_060"]
    loaded = scenarios.load_scenarios(scenario_id="erpnext_060")[0]
    assert loaded["query"] == raw["query"]
    assert loaded["page"] == raw["page"]


def test_built_ins_load_renamed_under_new_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_VAR, "new")
    loaded = scenarios.load_scenarios(scenario_id="erpnext_060")[0]
    assert loaded["page"]["filters"] == [["party_name", "=", "Wrenmoor Hospital Trust"]]
    assert "Lakeside" not in loaded["description"]
    assert loaded["_is_builtin"] is True


def test_user_scenarios_are_never_renamed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_VAR, "new")
    mine = {"id": "mine_001", "query": "What does Metro Transit Works owe?"}
    monkeypatch.setattr(scenarios, "_load_user_scenarios", lambda: [{**mine, "_kind": "chat", "_is_builtin": False}])
    loaded = scenarios.load_scenarios(scenario_id="mine_001")[0]
    assert loaded["query"] == mine["query"]


_OLD_FULL = re.compile("|".join(re.escape(old) for old, _ in RENAMES))
_OLD_SHORT = re.compile(r"\b(" + "|".join(re.escape(old) for old, _ in SHORT_FORMS) + r")\b(?! Supply)")
_OLD_SNAKE = re.compile(
    r"(?<![a-z0-9])("
    + "|".join(re.escape(demo_names._snake(o)) for o, _ in (*RENAMES, *SHORT_FORMS))
    + r")(?!_supply)(?=s?(?:_|$))"
)
_OLD_DOMAIN = re.compile(r"\b(" + "|".join(re.escape(old) for old, _ in demo_names.DOMAINS) + r")\.example")


def test_no_built_in_keeps_an_old_name_under_new_names() -> None:
    left = {}
    for sid, raw in _raw_builtins().items():
        text = yaml.safe_dump(with_demo_names(raw, "new"), allow_unicode=True, width=10_000)
        found = _OLD_FULL.findall(text) + _OLD_SHORT.findall(text) + _OLD_DOMAIN.findall(text)
        found += [k for k in (with_demo_names(raw, "new").get("quality_criteria") or {}) if _OLD_SNAKE.search(k)]
        if found:
            left[sid] = sorted(set(found))
    assert left == {}


def test_every_renamed_built_in_still_validates() -> None:
    for sid, raw in _raw_builtins().items():
        renamed = with_demo_names(raw, "new")
        if renamed == raw:
            continue
        scenarios.validate_scenario_yaml(yaml.safe_dump(renamed, allow_unicode=True, sort_keys=False))
        assert renamed["id"] == sid


# Renamed companies' first words, and where one stays in the built-ins on
# purpose: it names something else there.
_FIRST_WORDS = sorted({old.split()[0] for old, _ in RENAMES} - {"Rick", "Jonas"})
_STAYS = re.compile(
    r"\b(?:(?:Rachel )?Dunmore"  # the demo's sales manager, who keeps the name
    r"|Northgate Supply"  # a company of the scenarios' own
    r"|Maple House)\b"  # a building in the standing-facts scenarios
)


def _unpaired(text: str) -> list[str]:
    """The renamed companies' first words still in ``text`` once renamed."""
    rest = _STAYS.sub("", renamed_text(text))
    return re.findall(r"(?<![\w-])(?:" + "|".join(_FIRST_WORDS) + r")(?![\w-])", rest)


def test_no_built_in_uses_a_short_form_without_a_pair() -> None:
    # test_no_built_in_keeps_an_old_name_under_new_names knows only the short
    # forms already paired. This one starts from the companies, so a scenario
    # that says just "Tidewater" fails until SHORT_FORMS has it.
    left = {
        sid: found
        for sid, raw in _raw_builtins().items()
        if (found := sorted(set(_unpaired(yaml.safe_dump(raw, allow_unicode=True, width=10_000)))))
    }
    assert left == {}, "Add each to SHORT_FORMS, or to _STAYS when it names something else"


def test_the_short_form_check_sees_one_without_a_pair() -> None:
    assert _unpaired("What does Tidewater owe? And Allegheny's fleet?") == ["Tidewater", "Allegheny"]
    assert _unpaired("Metro owes $4,700, says Rachel Dunmore of Maple House and Northgate Supply.") == []
