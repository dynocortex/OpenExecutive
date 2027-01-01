"""Rows only an older install can hold, for tests of how they're read."""
from __future__ import annotations

from pathlib import Path


def archive_the_principal(person_id: int, db_path: Path | None = None) -> bool:
    """Archive the principal's row as installs could before
    ``people.store.archive_person`` refused it: the roster then has no active
    principal. True if a row changed."""
    from openexecutive.people import store as people_store

    with people_store._get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE people SET archived = 1, updated_at = datetime('now') WHERE id = ? AND archived = 0", (person_id,)
        )
        return cursor.rowcount > 0
