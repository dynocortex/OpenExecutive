"""The one-time reset of research watches saved at the old MEDIUM floor
(monitoring.store._migrate_research_medium_floors)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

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


def test_a_medium_a_person_set_is_kept(tmp_path: Path) -> None:
    """The watch list's PATCH records the floor a person picked; that watch
    keeps its MEDIUM."""
    import json

    db = tmp_path / "episodic.db"
    ms.initialize_db(db)
    chosen = _watch(db, "r-chosen", "research", "medium")
    default = _watch(db, "r-default", "research", "medium")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, "
            "event_type TEXT NOT NULL, session_id TEXT, turn_id TEXT, actor TEXT, summary TEXT NOT NULL, details_json TEXT)"
        )
        conn.execute(
            "INSERT INTO audit_log (ts, event_type, summary, details_json) VALUES ('t', 'tool_invocation', 's', ?)",
            (json.dumps({"tool": "watchlist.patch", "watchlist_id": chosen, "changes": ["severity_floor=medium"]}),),
        )
        conn.execute("DELETE FROM monitoring_migrations WHERE name = ?", (ms._MIGRATION_RESEARCH_MEDIUM_FLOORS,))
    ms.initialize_db(db)
    assert _floor(db, chosen) == AlertSeverity.MEDIUM
    assert _floor(db, default) == AlertSeverity.LOW


def test_a_failure_leaves_neither_the_claim_nor_the_change(tmp_path: Path) -> None:
    db = tmp_path / "episodic.db"
    ms.initialize_db(db)
    wid = _watch(db, "r-medium", "research", "medium")
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM monitoring_migrations WHERE name = ?", (ms._MIGRATION_RESEARCH_MEDIUM_FLOORS,))
        # Fails the update after the claim: a trigger that refuses it.
        conn.execute(
            "CREATE TRIGGER refuse BEFORE UPDATE OF severity_floor ON watchlist "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    conn = sqlite3.connect(db, isolation_level=None)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            ms._migrate_research_medium_floors(conn)
        claimed = conn.execute(
            "SELECT COUNT(*) FROM monitoring_migrations WHERE name = ?", (ms._MIGRATION_RESEARCH_MEDIUM_FLOORS,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert claimed == 0
    assert _floor(db, wid) == AlertSeverity.MEDIUM

