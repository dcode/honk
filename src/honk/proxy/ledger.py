"""Rolling-24h credit ledger, persisted so a restart doesn't reset the daily budget.

One row per completed request. Rows older than the window are pruned. The proxy is a
single long-lived process, so SQLite here is about durability, not sharing.
"""

from __future__ import annotations

import contextlib
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

DAY_SECONDS = 24 * 60 * 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    ts REAL NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    credits INTEGER NOT NULL,
    model TEXT,
    path TEXT
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage (ts);
"""


class CreditLedger:
    """``None`` path keeps everything in memory (tests, or when the state dir is unusable)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path) if path is not None else ":memory:")
        with contextlib.suppress(sqlite3.DatabaseError):
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def record(
        self,
        ts: float,
        *,
        input_tokens: int,
        output_tokens: int,
        credits: int,
        model: str | None,
        path: str | None,
    ) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?)",
                (ts, input_tokens, output_tokens, credits, model, path),
            )

    def window(self, now: float, span: float = DAY_SECONDS) -> list[tuple[float, int]]:
        """``(timestamp, credits)`` rows inside the window, oldest first; prunes the rest."""
        with self._db:
            self._db.execute("DELETE FROM usage WHERE ts <= ?", (now - span,))
        rows = self._db.execute(
            "SELECT ts, credits FROM usage WHERE credits > 0 ORDER BY ts"
        ).fetchall()
        return [(float(ts), int(credits)) for ts, credits in rows]

    def close(self) -> None:
        self._db.close()
