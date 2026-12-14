"""Small local audit store with no account names or tokens."""

import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
  observed_at INTEGER NOT NULL, account_key TEXT NOT NULL,
  priority INTEGER NOT NULL, short_used REAL, short_reset INTEGER,
  weekly_used REAL, weekly_reset INTEGER, fresh INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS observations_time ON observations(observed_at);
CREATE TABLE IF NOT EXISTS changes (
  changed_at INTEGER NOT NULL, account_key TEXT NOT NULL,
  before_priority INTEGER NOT NULL, after_priority INTEGER NOT NULL
);
"""


class History:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def observation(self, *, now: int, key: str, priority: int, quota: Any) -> None:
        self.db.execute(
            "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?)",
            (
                now,
                key,
                priority,
                quota.short.used if quota else None,
                quota.short.reset if quota else None,
                quota.weekly.used if quota else None,
                quota.weekly.reset if quota else None,
                int(bool(quota)),
            ),
        )

    def change(self, now: int, key: str, before: int, after: int) -> None:
        self.db.execute("INSERT INTO changes VALUES (?,?,?,?)", (now, key, before, after))

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def recent(self, limit: int = 20) -> list[tuple[Any, ...]]:
        return self.db.execute(
            "SELECT observed_at,account_key,priority,short_used,weekly_used,fresh "
            "FROM observations ORDER BY observed_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
