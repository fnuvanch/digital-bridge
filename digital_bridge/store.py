"""SQLite bridge store: idempotent incident upsert plus per-source sync cursor.

A connection is opened per operation so the store is safe to call from an
asyncio app and to share with a second process (WAL + busy_timeout).
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from digital_bridge.models import Incident

BUSY_TIMEOUT_MS = 5000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    sys_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    number TEXT NOT NULL,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    pipeline_status TEXT NOT NULL DEFAULT 'new',
    first_seen_at TEXT NOT NULL,
    last_synced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incidents_number ON incidents(number);
CREATE TABLE IF NOT EXISTS sync_cursor (
    source TEXT PRIMARY KEY,
    cursor_utc TEXT NOT NULL
);
"""


@dataclass
class UpsertResult:
    inserted: int
    updated: int
    unchanged: int


class StoredIncident(Incident):
    pipeline_status: str
    first_seen_at: datetime
    last_synced_at: datetime


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class BridgeStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction per use: commit on success, roll back on error, always close."""
        conn = sqlite3.connect(self.db_path, timeout=BUSY_TIMEOUT_MS / 1000,
                               check_same_thread=False)
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn
        finally:
            conn.close()

    def upsert_incidents(self, incidents: list[Incident]) -> UpsertResult:
        inserted = updated = unchanged = 0
        now = _to_iso(_now())
        with self._connect() as conn:
            for inc in incidents:
                row = conn.execute("SELECT updated_at FROM incidents WHERE sys_id = ?",
                                   (inc.sys_id,)).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO incidents (sys_id, source, number, data_json, updated_at, "
                        "first_seen_at, last_synced_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (inc.sys_id, inc.source, inc.number, inc.model_dump_json(),
                         _to_iso(inc.updated_at), now, now))
                    inserted += 1
                elif inc.updated_at > _from_iso(row["updated_at"]):
                    conn.execute(
                        "UPDATE incidents SET source = ?, number = ?, data_json = ?, "
                        "updated_at = ?, last_synced_at = ? WHERE sys_id = ?",
                        (inc.source, inc.number, inc.model_dump_json(),
                         _to_iso(inc.updated_at), now, inc.sys_id))
                    updated += 1
                else:
                    # Same or older (stale copy): keep stored data, only record the sync.
                    conn.execute("UPDATE incidents SET last_synced_at = ? WHERE sys_id = ?",
                                 (now, inc.sys_id))
                    unchanged += 1
        return UpsertResult(inserted, updated, unchanged)

    def get_cursor(self, source: str) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute("SELECT cursor_utc FROM sync_cursor WHERE source = ?",
                               (source,)).fetchone()
        return _from_iso(row["cursor_utc"]) if row else None

    def set_cursor(self, source: str, cursor: datetime) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sync_cursor (source, cursor_utc) VALUES (?, ?) "
                "ON CONFLICT(source) DO UPDATE SET cursor_utc = excluded.cursor_utc",
                (source, _to_iso(cursor)))

    def list_incidents(self, limit: int = 100) -> list[StoredIncident]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM incidents ORDER BY updated_at DESC LIMIT ?",
                                (limit,)).fetchall()
        return [self._stored(r) for r in rows]

    def get_incident(self, number: str) -> StoredIncident | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM incidents WHERE number = ?", (number,)).fetchone()
        return self._stored(row) if row else None

    @staticmethod
    def _stored(row: sqlite3.Row) -> StoredIncident:
        base = Incident.model_validate_json(row["data_json"]).model_dump()
        return StoredIncident(**base, pipeline_status=row["pipeline_status"],
                              first_seen_at=_from_iso(row["first_seen_at"]),
                              last_synced_at=_from_iso(row["last_synced_at"]))
