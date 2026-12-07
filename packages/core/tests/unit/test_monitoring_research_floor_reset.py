"""The one-time reset of research watches saved at the old MEDIUM floor
(monitoring.store._migrate_research_medium_floors)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from openexecutive.alerts.models import AlertSeverity
from openexecutive.monitoring import store as ms


def _watch(db: Path, slug: str, origin: str, floor: str) -> int:
    wid = ms.insert_watchlist_item(slug=slug, signal_type="rss", target=f"https://{slug}.example/feed", db_path=db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE watchlist SET origin = ?, severity_floor = ? WHERE id = ?", (origin, floor, wid))
    return wid


def _floor(db: Path, wid: int) -> AlertSeverity:
    item = ms.get_watchlist_item(wid, db_path=db)
    assert item is not None
    return item.severity_floor


def test_research_watches_at_medium_go_to_low_once(tmp_path: Path) -> None:
    db = tmp_path / "episodic.db"
    ms.initialize_db(db)
    # As saved before the reset: forget that it ran.
    research = _watch(db, "r-medium", "research", "medium")
    suggested = _watch(db, "r-suggested", "research_proposed", "medium")
    loud = _watch(db, "r-high", "research", "high")
    manual = _watch(db, "m-medium", "manual", "medium")
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM monitoring_migrations WHERE name = ?", (ms._MIGRATION_RESEARCH_MEDIUM_FLOORS,))

    ms.initialize_db(db)
    assert _floor(db, research) == AlertSeverity.LOW
    assert _floor(db, suggested) == AlertSeverity.LOW
    assert _floor(db, loud) == AlertSeverity.HIGH  # any other floor stays
    assert _floor(db, manual) == AlertSeverity.MEDIUM  # someone's own choice stays

    # It ran once: a research watch saved at medium afterwards keeps it.
    later = _watch(db, "r-later", "research", "medium")
    ms.initialize_db(db)
    assert _floor(db, later) == AlertSeverity.MEDIUM
    with sqlite3.connect(db) as conn:
        runs = conn.execute(
            "SELECT COUNT(*) FROM monitoring_migrations WHERE name = ?", (ms._MIGRATION_RESEARCH_MEDIUM_FLOORS,)
        ).fetchone()[0]
    assert runs == 1
