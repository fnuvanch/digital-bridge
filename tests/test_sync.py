import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from digital_bridge.audit import AuditLog
from digital_bridge.resilience import TransientUpstreamError
from digital_bridge.sources.base import SyncPage
from digital_bridge.sources.servicenow import ServiceNowSource
from digital_bridge.store import BridgeStore
from digital_bridge.sync import SyncWorker
from mock_servicenow.server import create_app

USER, PASSWORD = "t-user", "t-pass"
NOW = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)


def stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def row(label, when):
    return {"short_description": label, "sys_updated_on": stamp(when)}


@pytest.fixture
async def rig(tmp_path):
    """Factory: real ServiceNowSource over the mock app, a tmp store and an audit log."""
    sources = []

    def build(seed, page_size=50):
        app = create_app(USER, PASSWORD, seed=seed, clock=lambda: NOW)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://snow")
        src = ServiceNowSource("http://snow", USER, PASSWORD, page_size=page_size,
                               retry_base_delay=0, client=client)
        sources.append(src)
        store = BridgeStore(tmp_path / "bridge.db")
        audit = AuditLog(tmp_path / "logs" / "audit.jsonl")
        worker = SyncWorker(src, store, audit, clock=lambda: NOW)
        return app, src, store, audit, worker

    yield build
    for src in sources:
        await src.aclose()


async def test_first_sync_uses_lookback(rig):
    *_, store, _audit, worker = rig([row("recent", NOW - timedelta(days=2)),
                                     row("ancient", NOW - timedelta(days=30))])
    r = await worker.run_once()
    assert (r.inserted, r.error) == (1, None)
    assert [i.short_description for i in store.list_incidents()] == ["recent"]
    assert worker.last_report is r


async def test_second_sync_is_incremental(rig):
    *_, store, _audit, worker = rig([row("a", NOW - timedelta(days=2)),
                                     row("b", NOW - timedelta(days=1))])
    first = await worker.run_once()
    assert first.inserted == 2 and first.cursor == NOW - timedelta(days=1)
    r = await worker.run_once()
    assert r.inserted == 0 and r.updated == 0
    assert r.unchanged == 1 and r.fetched == 1  # only the boundary-second row is refetched
    assert r.cursor == NOW - timedelta(days=1)


async def test_patched_incident_counts_as_updated(rig):
    app, src, *_rest, worker = rig([row("a", NOW - timedelta(days=2))])
    await worker.run_once()
    sys_id = next(iter(app.state.snow.incidents))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://snow",
                                 auth=(USER, PASSWORD)) as c:
        resp = await c.patch(f"/api/now/table/incident/{sys_id}", json={"short_description": "b"})
        assert resp.status_code == 200
    r = await worker.run_once()
    assert (r.updated, r.inserted, r.error) == (1, 0, None)
    assert r.cursor == NOW


async def test_failure_mid_paging_keeps_cursor(rig):
    seed = [row(f"i{n}", NOW - timedelta(hours=5 - n)) for n in range(5)]
    app, src, store, _audit, worker = rig(seed, page_size=2)
    before = store.get_cursor("servicenow")
    app.state.snow.chaos.fail_after_requests = 1  # first page succeeds, second request fails
    r = await worker.run_once()
    assert r.error and r.error.startswith("TransientUpstreamError: ")
    assert app.state.snow.chaos.hard_down is True  # the first page was served, then the mock flipped
    assert (r.fetched, r.inserted) == (0, 0)
    assert store.get_cursor("servicenow") == before
    assert store.list_incidents() == []


async def test_restart_resumes_from_persisted_cursor(rig):
    _app, src, store, audit, worker = rig([row("a", NOW - timedelta(days=2))])
    assert (await worker.run_once()).inserted == 1
    reopened = BridgeStore(store.db_path)
    assert reopened.get_cursor("servicenow") == NOW - timedelta(days=2)
    # lookback of 1 day would fetch nothing; only the persisted cursor refetches the boundary row
    restarted = SyncWorker(src, reopened, audit, lookback_days=1, clock=lambda: NOW)
    r = await restarted.run_once()
    assert (r.fetched, r.unchanged, r.inserted, r.error) == (1, 1, 0, None)
    assert r.cursor == NOW - timedelta(days=2)


async def test_audit_lines_written(rig, capsys):
    app, _src, _store, audit, worker = rig([row("a", NOW - timedelta(days=1))])
    await worker.run_once()
    app.state.snow.chaos.hard_down = True
    await worker.run_once()
    lines = [json.loads(x) for x in audit.path.read_text().splitlines()]
    assert [x["event"] for x in lines] == ["sync.completed", "sync.failed"]
    assert lines[0]["inserted"] == 1 and lines[0]["source"] == "servicenow"
    assert lines[1]["error"].startswith("TransientUpstreamError")
    assert datetime.fromisoformat(lines[0]["ts"]).utcoffset() == timedelta(0)
    out = capsys.readouterr()
    assert out.out == "" and out.err.count("sync.") == 2


async def test_audit_never_logs_credentials(rig):
    _app, _src, _store, audit, worker = rig([row("a", NOW - timedelta(days=1))])
    await worker.run_once()
    assert PASSWORD not in audit.path.read_text()


class SlowSource:
    name = "slow"

    def __init__(self):
        self.active = self.peak = self.calls = 0

    async def list_changed_since(self, cursor):
        self.active += 1
        self.calls += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.02)
        self.active -= 1
        return SyncPage(incidents=[], next_cursor=None)

    async def get(self, number):
        return None

    def breaker_snapshot(self):
        return {"state": "closed"}


class BrokenSource(SlowSource):
    async def list_changed_since(self, cursor):
        self.calls += 1
        raise TransientUpstreamError("boom")


async def test_concurrent_run_once_calls_do_not_overlap(tmp_path):
    src = SlowSource()
    worker = SyncWorker(src, BridgeStore(tmp_path / "b.db"), AuditLog(tmp_path / "a.jsonl"))
    reports = await asyncio.gather(worker.run_once(), worker.run_once(), worker.run_once())
    assert src.calls == 3 and src.peak == 1
    assert all(r.error is None and r.cursor is None for r in reports)
    assert reports[0].breaker == {"state": "closed"}


async def test_run_forever_survives_failures_and_stops(tmp_path):
    src = BrokenSource()
    worker = SyncWorker(src, BridgeStore(tmp_path / "b.db"), AuditLog(tmp_path / "a.jsonl"))
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(0.01, stop))
    await asyncio.sleep(0.15)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, 1)
    assert src.calls >= 2 and worker.last_report.error == "TransientUpstreamError: boom"


async def test_run_forever_stop_interrupts_the_wait(tmp_path):
    src = SlowSource()
    worker = SyncWorker(src, BridgeStore(tmp_path / "b.db"), AuditLog(tmp_path / "a.jsonl"))
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(3600, stop))
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert src.calls == 1
