"""Incremental sync: pull changed incidents from a source into the bridge store."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from digital_bridge.audit import AuditLog
from digital_bridge.sources.base import IncidentSource
from digital_bridge.store import BridgeStore


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class SyncReport:
    source: str
    started_at: datetime
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    cursor: datetime | None = None
    error: str | None = None
    breaker: dict = field(default_factory=dict)


class SyncWorker:
    def __init__(
        self,
        source: IncidentSource,
        store: BridgeStore,
        audit: AuditLog,
        *,
        lookback_days: int = 7,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._source = source
        self._store = store
        self._audit = audit
        self._lookback = timedelta(days=lookback_days)
        self._clock = clock
        self._lock = asyncio.Lock()
        self.last_report: SyncReport | None = None

    async def run_once(self) -> SyncReport:
        """One sync pass. Never raises; failures land in ``report.error`` with state untouched."""
        async with self._lock:
            name = self._source.name
            report = SyncReport(source=name, started_at=self._clock())
            try:
                stored = await asyncio.to_thread(self._store.get_cursor, name)
                report.cursor = stored
                since = stored or report.started_at - self._lookback
                page = await self._source.list_changed_since(since)
                report.fetched = len(page.incidents)
                result = await asyncio.to_thread(self._store.upsert_incidents, page.incidents)
                report.inserted, report.updated, report.unchanged = (
                    result.inserted, result.updated, result.unchanged)
                if page.next_cursor is not None:
                    await asyncio.to_thread(self._store.set_cursor, name, page.next_cursor)
                    report.cursor = page.next_cursor
            except Exception as exc:
                report.error = f"{type(exc).__name__}: {exc}"
            report.breaker = self._source.breaker_snapshot()
            self.last_report = report
            self._audit.write(
                "sync.failed" if report.error else "sync.completed",
                source=name, fetched=report.fetched, inserted=report.inserted,
                updated=report.updated, unchanged=report.unchanged,
                cursor=report.cursor.isoformat() if report.cursor else None,
                error=report.error, breaker_state=report.breaker.get("state"),
            )
            return report

    async def run_forever(self, interval_seconds: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:  # run_once already reports failures; keep the loop alive regardless
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            except asyncio.TimeoutError:
                pass
