"""Unit tests for CompanyProfile."""
import builtins
import tempfile
from pathlib import Path

import pytest

from openexecutive.memory.company_profile import CompanyProfile


def test_empty_profile():
    profile = CompanyProfile()
    assert profile.is_empty()
    assert profile.to_prompt_block() == ""


def test_profile_with_name():
    profile = CompanyProfile(name="Acme Corp", industry="B2B SaaS", stage="Series A")
    assert not profile.is_empty()
    block = profile.to_prompt_block()
    assert "Acme Corp" in block
    assert "B2B SaaS" in block
    assert "Series A" in block


def test_profile_yaml_roundtrip():
    profile = CompanyProfile(
        name="TestCo",
        industry="Fintech",
        stage="Seed",
        headcount=12,
        annual_revenue_arr=500000.0,
    )

    with tempfile.NamedTemporaryFile(suffix=".yaml", delete=False) as f:
        path = Path(f.name)

    try:
        profile.save_to_yaml(path)
        loaded = CompanyProfile.load_from_yaml(path)

        assert loaded.name == "TestCo"
        assert loaded.industry == "Fintech"
        assert loaded.headcount == 12
        assert loaded.annual_revenue_arr == 500000.0
    finally:
        path.unlink(missing_ok=True)


def test_profile_yaml_io_pins_utf8(tmp_path: Path, monkeypatch):
    """profile.yaml must be read and written as UTF-8, not the platform default.

    save_to_yaml goes through yaml.dump with allow_unicode=False, so anything it
    writes is pure ASCII. But profile.yaml is routinely hand-edited, and such a
    file is UTF-8 — read at the platform default (cp1252 on Windows) a single
    em dash came back as three characters, silently corrupting the cached
    company-profile prompt block instead of raising. Worse,
    _restore_slot_state re-saved the mojibake, persisting it to the live file.

    Asserts the contract (both sites pass an explicit encoding) rather than the
    symptom: the locale cannot be faked from Python, so a symptom test would be
    inert on the UTF-8 platform CI runs on. The value assertions below then
    confirm the content actually round-trips.
    """
    opened: list[str | None] = []
    real_open = builtins.open

    def guarded_open(file, mode="r", *args, **kwargs):
        if "b" not in mode and str(file).endswith("profile.yaml"):
            opened.append(kwargs.get("encoding"))
            kwargs.setdefault("encoding", "utf-8")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    path = tmp_path / "profile.yaml"
    path.write_text(
        "company:\n"
        "  name: Consultório Ação\n"
        "  stage: Pré-operacional — em fase de abertura\n"
        "  mission: Orçamento ≈ R$ 300 → presença digital\n",
        encoding="utf-8",
    )

    loaded = CompanyProfile.load_from_yaml(path)
    loaded.save_to_yaml(tmp_path / "out" / "profile.yaml")
    monkeypatch.undo()

    # Both the read and the write passed an explicit encoding.
    assert opened == ["utf-8", "utf-8"]

    assert loaded.name == "Consultório Ação"
    assert loaded.stage == "Pré-operacional — em fase de abertura"
    assert loaded.mission == "Orçamento ≈ R$ 300 → presença digital"
    # The em dash must survive as one character, not three mojibake bytes.
    assert loaded.stage.count("—") == 1
    assert "â" not in loaded.stage


def test_prompt_block_includes_financials():
    from openexecutive.memory.company_profile import Financials

    profile = CompanyProfile(
        name="BurnCo",
        industry="SaaS",
        stage="Series A",
        financials=Financials(burn_rate_monthly=300000.0, runway_months=8.0),
    )
    block = profile.to_prompt_block()
    assert "300,000" in block
    assert "8.0 months" in block


def test_save_to_yaml_is_atomic(tmp_path: Path, monkeypatch):
    """A failure mid-dump must leave the previous profile.yaml untouched.

    The onboarding route rolls its session back on a build failure on the
    assumption that the on-disk profile every other subsystem loads survived.
    A plain open(path, "w") truncates before yaml.dump writes a byte.
    """
    import yaml

    path = tmp_path / "profile.yaml"
    CompanyProfile(name="Before").save_to_yaml(path)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(yaml, "dump", boom)
    try:
        CompanyProfile(name="After").save_to_yaml(path)
    except OSError:
        pass
    else:  # pragma: no cover - the monkeypatch must propagate
        raise AssertionError("save_to_yaml swallowed the failure")
    monkeypatch.undo()

    assert CompanyProfile.load_from_yaml(path).name == "Before"
    assert [p.name for p in tmp_path.iterdir()] == ["profile.yaml"], "temp file left behind"


def test_save_to_yaml_preserves_mode(tmp_path: Path):
    """Rename creates a new inode; an operator's chmod must survive it.

    0o664 rather than 0o600 on purpose: the temp file is always created
    0o600, so a mode equal to the default would pass even if the fchmod
    that carries the destination's mode across were removed.
    """
    import os
    import stat

    path = tmp_path / "profile.yaml"
    CompanyProfile(name="Before").save_to_yaml(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "fresh profile should be private"
    os.chmod(path, 0o664)

    CompanyProfile(name="After").save_to_yaml(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o664
    assert CompanyProfile.load_from_yaml(path).name == "After"
    assert [p.name for p in tmp_path.iterdir()] == ["profile.yaml"]


def test_save_to_yaml_through_symlink_keeps_link_and_target_mode(tmp_path: Path):
    """A symlinked profile path writes the target and never uses the link's 0777.

    The target is chmod'd 0o640 (not the 0o600 default) so the test also
    proves the mode carried across came from the target, not the link.
    """
    import os
    import stat

    target = tmp_path / "volume" / "profile.yaml"
    target.parent.mkdir()
    CompanyProfile(name="Before").save_to_yaml(target)
    os.chmod(target, 0o640)
    link = tmp_path / "profile.yaml"
    link.symlink_to(target)

    CompanyProfile(name="After").save_to_yaml(link)

    assert link.is_symlink(), "the symlink must survive the save"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert CompanyProfile.load_from_yaml(link).name == "After"
    assert [p.name for p in target.parent.iterdir()] == ["profile.yaml"]


def test_save_to_yaml_replaces_a_symlink_loop(tmp_path: Path):
    """A looped symlink at the profile path is broken config, not a crash.

    Path.resolve() raises RuntimeError on 3.11 for a loop; save_to_yaml must
    fall back rather than let that escape (the profile-editor route has no
    handler for it). The loop is replaced by a private regular file.
    """
    import stat

    link = tmp_path / "profile.yaml"
    link.symlink_to(link)

    CompanyProfile(name="X").save_to_yaml(link)

    assert not link.is_symlink()
    assert stat.S_IMODE(link.stat().st_mode) == 0o600
    assert CompanyProfile.load_from_yaml(link).name == "X"
    assert [p.name for p in tmp_path.iterdir()] == ["profile.yaml"]


def test_concurrent_saves_do_not_break_each_other(tmp_path: Path):
    """Two writers on one path must both succeed (last writer wins)."""
    import threading

    path = tmp_path / "profile.yaml"
    errors: list[BaseException] = []

    def _worker(name: str) -> None:
        try:
            for _ in range(40):
                CompanyProfile(name=name).save_to_yaml(path)
        except BaseException as exc:  # noqa: BLE001 - collecting for the assert
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(f"w{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert CompanyProfile.load_from_yaml(path).name.startswith("w")
    assert [p.name for p in tmp_path.iterdir()] == ["profile.yaml"]


def test_profile_vendors_and_tickers_render_and_roundtrip(tmp_path: Path):
    profile = CompanyProfile(name="Acme", vendors=["Stripe", "AWS"], tickers=["ACME"])
    block = profile.to_prompt_block()
    assert "Vendors: Stripe, AWS" in block and "Tracked tickers: ACME" in block
    path = tmp_path / "p.yaml"
    profile.save_to_yaml(path)
    loaded = CompanyProfile.load_from_yaml(path)
    assert loaded.vendors == ["Stripe", "AWS"] and loaded.tickers == ["ACME"]
    # Older profile files without the fields still load.
    assert CompanyProfile.model_validate({"name": "Old"}).vendors == []


def _priorities_profile(items: list[str], year: int | None = None) -> CompanyProfile:
    from openexecutive.memory.company_profile import StrategicPriorities

    return CompanyProfile(name="Acme", strategic_priorities=StrategicPriorities(current_year=items, year=year))


def test_new_priorities_are_stamped_with_the_year(tmp_path: Path):
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Launch same-day delivery"]).save_to_yaml(path, year=2026)
    loaded = CompanyProfile.load_from_yaml(path)
    assert loaded.strategic_priorities.year == 2026
    assert "**Strategic Priorities (set for 2026)**:" in loaded.to_prompt_block()
    assert "Current Year" not in loaded.to_prompt_block()


def test_unchanged_priorities_keep_their_year_next_year(tmp_path: Path):
    # Any later save (a mission edit in January, say) must not move last
    # year's list into this year, even from a writer that drops the field,
    # as the settings PATCH does (its model has no year).
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Launch same-day delivery"]).save_to_yaml(path, year=2026)
    loaded = CompanyProfile.load_from_yaml(path)
    patched = loaded.model_copy(
        update={"mission": "Faster", "strategic_priorities": {"current_year": ["Launch same-day delivery"]}}
    )
    CompanyProfile.model_validate(patched.model_dump()).save_to_yaml(path, year=2027)
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == 2026


def test_changed_priorities_take_this_year(tmp_path: Path):
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Launch same-day delivery"]).save_to_yaml(path, year=2026)
    loaded = CompanyProfile.load_from_yaml(path)
    loaded.strategic_priorities.current_year = ["Open a second warehouse"]
    loaded.save_to_yaml(path, year=2027)
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == 2027


def test_a_legacy_list_stays_without_a_year(tmp_path: Path):
    # Saved before the year was kept: its year can't be known, so it isn't
    # guessed, and the prompt says so rather than calling it this year's.
    path = tmp_path / "profile.yaml"
    path.write_text(
        "company:\n  name: Acme\n  strategic_priorities:\n    current_year:\n    - Grow\n", encoding="utf-8"
    )
    loaded = CompanyProfile.load_from_yaml(path)
    loaded.mission = "Faster"
    loaded.save_to_yaml(path, year=2027)
    again = CompanyProfile.load_from_yaml(path)
    assert again.strategic_priorities.year is None
    assert "**Strategic Priorities (year not recorded)**:" in again.to_prompt_block()


def test_a_year_the_writer_gives_is_kept_and_an_empty_list_has_none(tmp_path: Path):
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Grow"], year=2025).save_to_yaml(path, year=2027)
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == 2025
    _priorities_profile([], year=2025).save_to_yaml(path, year=2027)
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year is None


def test_the_stamp_reads_the_workspace_zone(tmp_path: Path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from openexecutive.memory import company_profile

    zone = ZoneInfo("Pacific/Kiritimati")
    monkeypatch.setattr("openexecutive.memory.workspace_settings.get_user_timezone", lambda *a, **k: zone)
    assert company_profile._company_year() == datetime.now(zone).year
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Grow"]).save_to_yaml(path)
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == datetime.now(zone).year


def test_now_confirms_an_unchanged_list_for_this_year(tmp_path: Path):
    # Setup in January with last year's goals: the person has just said
    # they are this year's.
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Grow"]).save_to_yaml(path, year=2026)
    loaded = CompanyProfile.load_from_yaml(path)
    loaded.save_to_yaml(path, year=2027)
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == 2026
    loaded.save_to_yaml(path, year=2027, priorities="now")
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == 2027


@pytest.mark.parametrize("incoming", [2026, None])
def test_keep_writes_the_year_as_loaded_over_another_companys_file(tmp_path: Path, incoming):
    # A whole profile put back over another company's: the stamp would see a
    # changed list and say 2027; "keep" writes it as it was, none included.
    path = tmp_path / "profile.yaml"
    _priorities_profile(["Expand"], year=2026).save_to_yaml(path, year=2026)
    _priorities_profile(["Grow"], year=incoming).save_to_yaml(path, year=2027, priorities="keep")
    assert CompanyProfile.load_from_yaml(path).strategic_priorities.year == incoming
