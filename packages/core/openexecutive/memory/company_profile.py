from __future__ import annotations

import contextlib
import os
import secrets
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

# Held around a load → change → save of the profile by the writers that edit
# it in place (PATCH /company-profile, the update_company_profile chat tool),
# so two concurrent edits never silently drop one another. save_to_yaml's
# rename already keeps the file itself whole.
PROFILE_EDIT_LOCK = threading.Lock()


class TargetCustomer(BaseModel):
    profile: str = ""
    pain_points: list[str] = Field(default_factory=list)


class CompetitiveLandscape(BaseModel):
    primary_competitors: list[str] = Field(default_factory=list)
    competitive_advantages: list[str] = Field(default_factory=list)


class OrgStructure(BaseModel):
    departments: list[str] = Field(default_factory=list)
    leadership_team: list[str] = Field(default_factory=list)


# How save_to_yaml sets the priorities' year:
# - "stamp": an edit (the settings PATCH, the chat tool): a changed list gets
#   this year, an unchanged one keeps the year on disk;
# - "now": the list is this year's as it stands (setup and the wizard, where
#   the person states this year's goals; a bundled fixture or demo loaded);
# - "keep": the year exactly as loaded, None included (a whole profile put
#   back: a client's slot switched in, the user's own backup restored).
PrioritiesYear = Literal["stamp", "now", "keep"]


class StrategicPriorities(BaseModel):
    current_year: list[str] = Field(default_factory=list)
    north_star_metric: str = ""
    # The year the list was set for, in the company's time zone. save_to_yaml
    # stamps it whenever the list changes, so last year's list never reads as
    # this year's. None on a profile saved before the year was kept.
    year: int | None = None


class Culture(BaseModel):
    values: list[str] = Field(default_factory=list)
    operating_principles: list[str] = Field(default_factory=list)


class Financials(BaseModel):
    burn_rate_monthly: float | None = None
    runway_months: float | None = None
    key_metrics: dict[str, Any] = Field(default_factory=dict)


class CompanyProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = ""
    # The company's own site, as setup read it (https://example.com/).
    website: str = ""
    industry: str = ""
    stage: str = ""
    founding_year: int | None = None
    headcount: int | None = None
    annual_revenue_arr: float | None = None
    mission: str = ""
    vision: str = ""
    target_customer: TargetCustomer = Field(default_factory=TargetCustomer)
    competitive_landscape: CompetitiveLandscape = Field(
        default_factory=CompetitiveLandscape
    )
    org_structure: OrgStructure = Field(default_factory=OrgStructure)
    strategic_priorities: StrategicPriorities = Field(
        default_factory=StrategicPriorities
    )
    culture: Culture = Field(default_factory=Culture)
    financials: Financials = Field(default_factory=Financials)
    # External entities the company depends on or tracks. Named here so the
    # research watchlist policy can treat a watch on them as grounded in
    # company data (auto-added) rather than inferred (needs approval).
    vendors: list[str] = Field(default_factory=list)  # e.g. ["Stripe", "AWS"]
    tickers: list[str] = Field(default_factory=list)  # own + competitor tickers

    @classmethod
    def load_from_yaml(cls, path: Path | str) -> CompanyProfile:
        path = Path(path)
        if not path.exists():
            return cls()
        # Explicit UTF-8: profile.yaml is routinely hand-edited, so it can hold
        # real non-ASCII text. Without this, the platform default (cp1252 on
        # Windows) silently mojibakes it into the cached company-profile prompt
        # block rather than raising.
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        company_data = data.get("company", data)
        return cls.model_validate(company_data)

    def save_to_yaml(
        self, path: Path | str, *, year: int | None = None, priorities: PrioritiesYear = "stamp",
    ) -> None:
        """Write the profile. ``priorities`` says how the priorities' year is
        set (``PrioritiesYear``); ``year`` is the company's current year for
        it, read from the workspace's time zone when left out."""
        # Resolve first so a symlinked profile path (a common deployment
        # pattern for COMPANY_PROFILE_PATH) is written at its target and the
        # link survives, instead of being replaced by a regular file. A
        # symlink loop raises RuntimeError on 3.11 and OSError on 3.13; fall
        # back to the unresolved path and let the open() below report it.
        path = Path(path)
        try:
            path = path.resolve()
        except (OSError, RuntimeError):
            path = path.absolute()
        path.parent.mkdir(parents=True, exist_ok=True)
        if priorities != "keep":
            self._stamp_priorities_year(path, year, now=priorities == "now")
        data = {"company": self.model_dump()}
        # Write-then-rename so a failure mid-dump (disk full, unrepresentable
        # value) can never leave a truncated profile behind: every other
        # subsystem loads this file, and callers such as the onboarding
        # route roll back on failure assuming the old profile survived.
        #
        # - O_EXCL via `opener`: the temp name is created fresh and never
        #   follows a pre-planted symlink. Going through open() (not
        #   os.fdopen) keeps the explicit-encoding contract visible.
        # - A random component plus O_EXCL: two processes on one volume
        #   (both PID 1 in their containers) cannot collide.
        # - The temp is always created 0600 and only widened to the
        #   destination's mode after fsync, right before the rename. A
        #   crash leftover (SIGKILL, OOM) is therefore private clutter,
        #   never a readable copy of the financials. There is no sweep of
        #   leftovers: one cannot be told apart from another process's
        #   in-flight file, and unlinking that makes its rename fail.
        # - The destination's mode is carried over: rename creates a new
        #   inode, so a file an operator chmod'd 0600 would otherwise
        #   silently revert to the umask default. A symlink's own mode
        #   (always 0777) is never used.
        # - fsync file and directory: a hard crash between write and
        #   rename must not leave a zero-length profile.
        tmp_path = path.with_name(f".tmp-{os.getpid()}-{secrets.token_hex(4)}-{path.name}")
        existing_mode: int | None = None
        with contextlib.suppress(OSError):
            st = path.lstat()
            if not stat.S_ISLNK(st.st_mode):
                existing_mode = stat.S_IMODE(st.st_mode)

        def _exclusive(p: str, flags: int) -> int:
            return os.open(p, flags | os.O_EXCL, 0o600)

        try:
            with open(tmp_path, "w", encoding="utf-8", opener=_exclusive) as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
                if existing_mode is not None and hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), existing_mode)
            os.replace(tmp_path, path)
            with contextlib.suppress(OSError):
                dir_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
            raise

    def _stamp_priorities_year(self, path: Path, year: int | None, *, now: bool = False) -> None:
        """Keep ``strategic_priorities.year`` true to the list being written
        (``PrioritiesYear``'s "stamp" and "now").

        An empty list carries no year. With ``now``, a list gets this year as
        it is. Otherwise, as an edit (the settings PATCH, the chat tool), the
        stamp is decided against the copy on disk, because not every writer
        knows the field:

        - an unchanged list keeps the stored year (a writer that dropped the
          field doesn't erase it, and a legacy list without one stays
          without one, since its year can't be known now);
        - a changed or new list gets this year, unless the writer gave it a
          year of its own.

        So an edit can't confirm an unchanged list for a new year (setup can,
        with "now"), and any change to a list, a typo's fix included, moves
        the whole list to this year.
        """
        priorities = self.strategic_priorities
        if not priorities.current_year:
            if priorities.year is not None:
                self.strategic_priorities = priorities.model_copy(update={"year": None})
            return
        if now:
            stamp = year if year is not None else _company_year()
            self.strategic_priorities = priorities.model_copy(update={"year": stamp})
            return
        stored = _stored_priorities(path)
        if stored is not None and stored.current_year == priorities.current_year:
            if priorities.year != stored.year:
                self.strategic_priorities = priorities.model_copy(update={"year": stored.year})
            return
        if priorities.year is not None and (stored is None or priorities.year != stored.year):
            return
        stamp = year if year is not None else _company_year()
        self.strategic_priorities = priorities.model_copy(update={"year": stamp})

    def to_prompt_block(self) -> str:
        if not self.name:
            return ""

        lines = ["## Company Context", ""]
        lines.append(f"**Company**: {self.name}")
        if self.website:
            lines.append(f"**Website**: {self.website}")
        if self.industry:
            lines.append(f"**Industry**: {self.industry}")
        if self.stage:
            lines.append(f"**Stage**: {self.stage}")
        if self.founding_year:
            lines.append(f"**Founded**: {self.founding_year}")
        if self.headcount:
            lines.append(f"**Headcount**: {self.headcount}")
        if self.annual_revenue_arr:
            lines.append(f"**ARR**: ${self.annual_revenue_arr:,.0f}")

        if self.mission:
            lines.extend(["", f"**Mission**: {self.mission}"])
        if self.vision:
            lines.append(f"**Vision**: {self.vision}")

        if self.target_customer.profile:
            lines.extend(["", "**Target Customer**:"])
            lines.append(f"  {self.target_customer.profile}")
            if self.target_customer.pain_points:
                lines.append("  Pain points: " + "; ".join(self.target_customer.pain_points))

        if self.competitive_landscape.primary_competitors:
            lines.extend(["", "**Competitive Landscape**:"])
            lines.append(
                "  Competitors: " + ", ".join(self.competitive_landscape.primary_competitors)
            )
            if self.competitive_landscape.competitive_advantages:
                lines.append(
                    "  Our advantages: "
                    + "; ".join(self.competitive_landscape.competitive_advantages)
                )

        if self.vendors or self.tickers:
            lines.extend(["", "**External Dependencies**:"])
            if self.vendors:
                lines.append("  Vendors: " + ", ".join(self.vendors))
            if self.tickers:
                lines.append("  Tracked tickers: " + ", ".join(self.tickers))

        if self.strategic_priorities.current_year:
            # The year as stored, never compared with today's: this block is
            # cached, so it holds nothing that changes with the clock. The
            # turn's <current_time> tells the model whether it has passed.
            set_for = self.strategic_priorities.year
            when = f"set for {set_for}" if set_for else "year not recorded"
            lines.extend(["", f"**Strategic Priorities ({when})**:"])
            for p in self.strategic_priorities.current_year:
                lines.append(f"  - {p}")
            if self.strategic_priorities.north_star_metric:
                lines.append(
                    f"  North Star: {self.strategic_priorities.north_star_metric}"
                )

        if self.culture.values:
            lines.extend(["", f"**Values**: {', '.join(self.culture.values)}"])

        if self.financials.burn_rate_monthly is not None:
            lines.extend(["", "**Financial Position**:"])
            lines.append(
                f"  Monthly burn: ${self.financials.burn_rate_monthly:,.0f}"
            )
            if self.financials.runway_months is not None:
                lines.append(f"  Runway: {self.financials.runway_months:.1f} months")
            for k, v in self.financials.key_metrics.items():
                lines.append(f"  {k}: {v}")

        if self.org_structure.leadership_team:
            lines.extend(["", "**Leadership**: " + ", ".join(self.org_structure.leadership_team)])

        return "\n".join(lines)

    def is_empty(self) -> bool:
        return not bool(self.name)


def _stored_priorities(path: Path) -> StrategicPriorities | None:
    """The priorities in the profile on disk, or None when there is no file
    or it can't be read (then the list being written counts as new)."""
    if not path.exists():
        return None
    try:
        return CompanyProfile.load_from_yaml(path).strategic_priorities
    except Exception:
        return None


def _company_year() -> int:
    """This year in the workspace's time zone (UTC if it can't be read)."""
    try:
        from openexecutive.memory.workspace_settings import get_user_timezone

        return datetime.now(get_user_timezone()).year
    except Exception:
        return datetime.now(UTC).year
