"""SQLite record of every fire attempt, plus the pause flag. One writer process."""

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

# Outcomes that end the story for a (ticket, status, entered_at, routine) entry.
OK = "ok"
FAILED = "failed"  # a clear failure that a later poll may retry
UNKNOWN = "unknown"  # the request may have been sent; never retried (no idempotency key)
PENDING = "pending"  # written before the request, so a crash cannot cause a second fire
DRY_RUN = "dry_run"
BASELINE = "baseline"  # recorded without firing, to adopt tickets that are already in flight

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fires (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    status TEXT NOT NULL,
    entered_at TEXT NOT NULL,
    routine TEXT NOT NULL,
    source TEXT NOT NULL,
    outcome TEXT NOT NULL,
    http_status INTEGER,
    fired_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS fires_entry ON fires (key, status, entered_at, routine);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass(frozen=True)
class FireRecord:
    key: str
    status: str
    entered_at: str
    routine: str
    source: str
    outcome: str
    http_status: int | None
    fired_at: str


class Store:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def recover_pending(self) -> int:
        """After a crash a pending row means the request may have gone out: mark it unknown."""
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE fires SET outcome = ? WHERE outcome = ?", (UNKNOWN, PENDING)
            )
            return cursor.rowcount

    def record(
        self,
        key: str,
        status: str,
        entered_at: str,
        routine: str,
        source: str,
        outcome: str,
        http_status: int | None = None,
    ) -> int:
        with self._lock, self._db:
            cursor = self._db.execute(
                "INSERT INTO fires (key, status, entered_at, routine, source, outcome, http_status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, status, entered_at, routine, source, outcome, http_status),
            )
            return int(cursor.lastrowid or 0)

    def finish(self, fire_id: int, outcome: str, http_status: int | None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE fires SET outcome = ?, http_status = ?,"
                " fired_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
                (outcome, http_status, fire_id),
            )

    def is_settled(
        self,
        key: str,
        status: str,
        entered_at: str,
        routine: str,
        *,
        dry_run: bool,
        max_attempts: int,
    ) -> bool:
        """True when this entry into a status must not fire again.

        A dry-run row only settles a dry run: it must not stop the real fire after DRY_RUN is
        switched off. A failed entry stays open until it has used up its attempts.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT outcome, COUNT(*) AS n FROM fires"
                " WHERE key = ? AND status = ? AND entered_at = ? AND routine = ?"
                " GROUP BY outcome",
                (key, status, entered_at, routine),
            ).fetchall()
        counts = {row["outcome"]: row["n"] for row in rows}
        if any(counts.get(o) for o in (OK, UNKNOWN, PENDING, BASELINE)):
            return True
        if counts.get(FAILED, 0) >= max_attempts:
            return True
        return dry_run and bool(counts.get(DRY_RUN))

    def failed_attempts(self, key: str, status: str, entered_at: str, routine: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n FROM fires"
                " WHERE key = ? AND status = ? AND entered_at = ? AND routine = ? AND outcome = ?",
                (key, status, entered_at, routine, FAILED),
            ).fetchone()
        return int(row["n"])

    def entry_outcome(self, key: str, status: str, entered_at: str, routine: str) -> str | None:
        """The most telling outcome recorded for one entry, or None when nothing was recorded."""
        with self._lock:
            rows = self._db.execute(
                "SELECT outcome FROM fires WHERE key = ? AND status = ? AND entered_at = ?"
                " AND routine = ? ORDER BY id DESC",
                (key, status, entered_at, routine),
            ).fetchall()
        return rows[0]["outcome"] if rows else None

    def fired_routines(self, key: str) -> set[str]:
        """Routines that have really fired for this ticket at any time."""
        with self._lock:
            rows = self._db.execute(
                "SELECT DISTINCT routine FROM fires WHERE key = ? AND outcome IN (?, ?, ?)",
                (key, OK, UNKNOWN, PENDING),
            ).fetchall()
        return {row["routine"] for row in rows}

    def recent(self, limit: int = 20) -> list[FireRecord]:
        with self._lock:
            rows = self._db.execute(
                "SELECT key, status, entered_at, routine, source, outcome, http_status, fired_at"
                " FROM fires ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [FireRecord(**dict(row)) for row in rows]

    def recent_failures(self, limit: int = 20) -> list[FireRecord]:
        with self._lock:
            rows = self._db.execute(
                "SELECT key, status, entered_at, routine, source, outcome, http_status, fired_at"
                " FROM fires WHERE outcome IN (?, ?) ORDER BY id DESC LIMIT ?",
                (FAILED, UNKNOWN, limit),
            ).fetchall()
        return [FireRecord(**dict(row)) for row in rows]

    def is_paused(self) -> bool:
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE name = 'paused'").fetchone()
        return row is not None and row["value"] == "1"

    def set_paused(self, paused: bool) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO settings (name, value) VALUES ('paused', ?)"
                " ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                ("1" if paused else "0",),
            )
