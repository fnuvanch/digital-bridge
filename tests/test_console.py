import asyncio
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from digital_bridge.audit import AuditLog
from digital_bridge.console.app import create_console_app
from digital_bridge.sources.servicenow import ServiceNowSource
from digital_bridge.store import BridgeStore
from digital_bridge.sync import SyncWorker
from mock_servicenow.server import create_app

USER, PASSWORD = "t-user", "t-pass"
NOW = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)
REPO = Path(__file__).resolve().parent.parent


def row(label, hours_ago):
    when = NOW - timedelta(hours=hours_ago)
    return {"short_description": label, "sys_updated_on": when.strftime("%Y-%m-%d %H:%M:%S"),
            "correlation_id": f"INC-{label}"}


@pytest.fixture
async def console(tmp_path):
    """Console app over a real source wired to the mock; returns (client, mock_client, worker)."""
    snow = create_app(USER, PASSWORD, seed=[row("a", 5), row("b", 3), row("c", 1)],
                      clock=lambda: NOW)
    src_client = httpx.AsyncClient(transport=httpx.ASGITransport(snow), base_url="http://snow")
    source = ServiceNowSource("http://snow", USER, PASSWORD, retry_base_delay=0, client=src_client)
    store = BridgeStore(tmp_path / "bridge.db")
    worker = SyncWorker(source, store, AuditLog(tmp_path / "audit.jsonl"), clock=lambda: NOW)
    app = create_console_app(store, worker, source, 30.0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as c, \
            httpx.AsyncClient(transport=httpx.ASGITransport(snow), base_url="http://snow",
                              auth=(USER, PASSWORD)) as mock:
        yield c, mock, worker
    await source.aclose()


async def test_incidents_endpoint_lists_synced(console):
    c, _mock, worker = console
    assert (await c.get("/api/incidents")).json() == []
    await worker.run_once()
    resp = await c.get("/api/incidents", params={"limit": 2})
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["short_description"] for r in rows] == ["c", "b"]
    assert rows[0]["pipeline_status"] and rows[0]["correlation_id"] == "INC-c"
    assert isinstance(rows[0]["updated_at"], str) and rows[0]["state_label"] == "New"


async def test_sync_endpoint_runs_worker(console):
    c, _mock, worker = console
    resp = await c.post("/api/sync")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["inserted"], body["error"]) == (3, None)
    assert body["started_at"] == NOW.isoformat()
    assert worker.last_report is not None
    assert len((await c.get("/api/incidents")).json()) == 3


async def test_status_reports_breaker_and_last_sync(console):
    c, _mock, worker = console
    before = (await c.get("/api/status")).json()
    assert before["last_sync"] is None and before["poll_interval_seconds"] == 30.0
    assert before["source"] == "servicenow" and before["breaker"]["state"] == "CLOSED"
    await worker.run_once()
    after = (await c.get("/api/status")).json()
    assert after["last_sync"]["inserted"] == 3 and after["last_sync"]["error"] is None
    assert after["breaker"]["state"] == "CLOSED"


async def test_console_survives_servicenow_down(console):
    c, mock, _worker = console
    await c.post("/api/sync")
    assert (await mock.post("/admin/chaos", json={"hard_down": True})).status_code == 200
    for _ in range(4):
        assert (await c.post("/api/sync")).status_code == 200
    incidents = await c.get("/api/incidents")
    assert incidents.status_code == 200 and len(incidents.json()) == 3
    status = await c.get("/api/status")
    assert status.status_code == 200
    body = status.json()
    assert body["breaker"]["state"] == "OPEN"
    assert body["last_sync"]["error"]


async def test_index_has_no_external_assets(console):
    c, _mock, _worker = console
    resp = await c.get("/")
    assert resp.status_code == 200 and "text/html" in resp.headers["content-type"]
    assert not re.search(r"""(?:src|href)\s*=\s*["']?(?:https?:)?//""", resp.text, re.I)
    for asset in re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", resp.text):
        got = await c.get(asset)
        assert got.status_code == 200, asset
        assert not re.search(r"https?://|@import", got.text)


def test_serve_without_env_exits_2(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SNOW_")}
    proc = subprocess.run([sys.executable, "-m", "digital_bridge", "serve"], cwd=tmp_path,
                          env={**env, "PYTHONPATH": str(REPO)}, capture_output=True, text=True,
                          timeout=30)
    assert proc.returncode == 2
    assert "SNOW_INSTANCE_URL" in proc.stderr


class FakeSource:
    name = "fake"

    def __init__(self):
        self.closed = 0

    def breaker_snapshot(self):
        return {"state": "CLOSED"}

    async def aclose(self):
        self.closed += 1


class FakeWorker:
    last_report = None

    def __init__(self, on_stop=None):
        self.started = asyncio.Event()
        self.finished = False
        self.interval = None
        self._on_stop = on_stop

    async def run_forever(self, interval, stop):
        self.interval = interval
        self.started.set()
        await stop.wait()
        if self._on_stop:
            raise self._on_stop
        self.finished = True


async def test_lifespan_runs_loop_and_stops_cleanly(tmp_path):
    worker, source = FakeWorker(), FakeSource()
    app = create_console_app(BridgeStore(tmp_path / "b.db"), worker, source, 7.0, run_loop=True)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(worker.started.wait(), 1)
        assert worker.interval == 7.0 and not worker.finished and source.closed == 0
    assert worker.finished and source.closed == 1


async def test_lifespan_closes_source_when_loop_raises(tmp_path):
    worker, source = FakeWorker(on_stop=RuntimeError("boom")), FakeSource()
    app = create_console_app(BridgeStore(tmp_path / "b.db"), worker, source, 1.0, run_loop=True)
    with pytest.raises(RuntimeError, match="boom"):
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(worker.started.wait(), 1)
    assert source.closed == 1


async def test_lifespan_without_run_loop_does_nothing(tmp_path):
    worker, source = FakeWorker(), FakeSource()
    app = create_console_app(BridgeStore(tmp_path / "b.db"), worker, source, 1.0)
    async with app.router.lifespan_context(app):
        assert not worker.started.is_set()
    assert source.closed == 0


async def test_wrong_host_header_rejected(console):
    c, _mock, _worker = console
    assert (await c.get("/api/status", headers={"Host": "evil.example"})).status_code == 400
    assert (await c.get("/api/status", headers={"Host": "localhost:8400"})).status_code == 200


async def test_cross_site_origin_post_rejected(console):
    c, _mock, worker = console
    for origin in ("http://evil.example", "http://127.0.0.1:9999"):
        r = await c.post("/api/sync", headers={"Origin": origin})
        assert r.status_code == 403, origin
    assert worker.last_report is None


async def test_null_origin_post_rejected(console):
    c, _mock, worker = console
    assert (await c.post("/api/sync", headers={"Origin": "null"})).status_code == 403
    assert worker.last_report is None


async def test_same_origin_or_absent_origin_post_allowed(console):
    c, _mock, _worker = console
    assert (await c.post("/api/sync")).status_code == 200
    assert (await c.post("/api/sync", headers={"Origin": "http://127.0.0.1"})).status_code == 200
    assert (await c.post("/api/sync", headers={"Origin": "http://localhost"})).status_code == 200


async def test_extra_allowed_host_for_bound_address(tmp_path):
    snow = create_app(USER, PASSWORD, seed=[])
    client = httpx.AsyncClient(transport=httpx.ASGITransport(snow), base_url="http://snow")
    source = ServiceNowSource("http://snow", USER, PASSWORD, retry_base_delay=0, client=client)
    store = BridgeStore(tmp_path / "b.db")
    worker = SyncWorker(source, store, AuditLog(tmp_path / "a.jsonl"))
    app = create_console_app(store, worker, source, 30.0, allowed_hosts=["127.0.0.1", "localhost", "10.0.0.5"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://10.0.0.5:8400") as c:
        assert (await c.get("/api/status")).status_code == 200
        assert (await c.post("/api/sync", headers={"Origin": "http://10.0.0.5:8400"})).status_code == 200
    await source.aclose()
