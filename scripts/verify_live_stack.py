"""Live drill: real mock-ServiceNow and console processes, real HTTP, a real SQLite file.

Steps (one PASS/FAIL line each; exit code 1 if any FAIL):
  1. seed check start the mock on a free port; `python -m mock_servicenow` seeds the 7 demo incidents itself
  2. first sync run a SyncWorker against a temp db: 7 inserted
  3. re-sync    run again: 0 inserted
  4. update     PATCH one incident on the mock: next sync reports 1 updated
  5. outage     hard_down, 4 syncs: breaker OPEN, stored cursor unchanged
  6. recovery   reset the mock, wait out the breaker: sync succeeds, breaker CLOSED
  7. console    `serve --with-mock` on free ports shows the 7 incidents; a second sync inserts 0

Needs no SNOW_* variables and no real ServiceNow: credentials are random and per run.
Uses only the standard library, httpx and the repo itself.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from digital_bridge.audit import AuditLog  # noqa: E402
from digital_bridge.resilience import CircuitBreaker  # noqa: E402
from digital_bridge.sources.servicenow import ServiceNowSource  # noqa: E402
from digital_bridge.store import BridgeStore  # noqa: E402
from digital_bridge.sync import SyncWorker  # noqa: E402
from mock_servicenow.seed import DEMO_INCIDENTS  # noqa: E402

BREAKER_RESET_SECONDS = 1.0
FAILURES: list[str] = []


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def report(name: str, ok: bool, detail: str) -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}", flush=True)
    if not ok:
        FAILURES.append(name)


def child_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SNOW_", "MOCK_SNOW_", "BRIDGE_"))}
    env["PYTHONPATH"] = str(ROOT)
    env.update(extra)
    return env


def start(args: list[str], env: dict[str, str], log: Path) -> subprocess.Popen:
    with log.open("wb") as fh:
        return subprocess.Popen([sys.executable, *args], cwd=ROOT, env=env, stdout=fh, stderr=fh)


def stop(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


async def wait_until(probe, what: str, proc: subprocess.Popen, log: Path, timeout: float = 20.0):
    """Poll ``probe`` (async, returns a truthy value when ready) until it is, or fail with the child's log."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{what}: process exited {proc.returncode}\n{log.read_text(errors='replace')[-800:]}")
        with contextlib.suppress(httpx.HTTPError):
            result = await probe()
            if result:
                return result
        await asyncio.sleep(0.1)
    raise RuntimeError(f"{what}: not ready after {timeout:.0f}s\n{log.read_text(errors='replace')[-800:]}")


async def quiet_sync(worker: SyncWorker):
    """run_once, with the audit line (stderr) swallowed so the drill output stays readable."""
    with contextlib.redirect_stderr(io.StringIO()):
        return await worker.run_once()


async def drill_sync(tmp: Path) -> None:
    port = free_port()
    user, password = f"drill-{secrets.token_urlsafe(6)}", secrets.token_urlsafe(16)
    base = f"http://127.0.0.1:{port}"
    mock_log = tmp / "mock.log"
    mock = start(["-m", "mock_servicenow", "--port", str(port)],
                 child_env({"MOCK_SNOW_USERNAME": user, "MOCK_SNOW_PASSWORD": password}), mock_log)
    source = None
    try:
        async with httpx.AsyncClient(base_url=base, auth=(user, password), timeout=3.0) as admin:
            async def mock_up():
                r = await admin.get("/api/now/table/incident", params={"sysparm_limit": 1})
                return r.status_code == 200

            await wait_until(mock_up, "mock ServiceNow", mock, mock_log)

            async def chaos(**body):
                r = await admin.post("/admin/chaos", json=body)
                r.raise_for_status()

            breaker = CircuitBreaker("servicenow", reset_timeout_seconds=BREAKER_RESET_SECONDS)
            source = ServiceNowSource(base, user, password, breaker=breaker, retry_base_delay=0.01)
            store = BridgeStore(tmp / "drill.db")
            worker = SyncWorker(source, store, AuditLog(tmp / "drill-audit.jsonl"))

            # 1. seed: the mock process loads DEMO_INCIDENTS on startup, so read them back through
            #    the source instead of creating them a second time.
            try:
                rows = (await admin.get("/api/now/table/incident",
                                        params={"sysparm_fields": "number"})).json()["result"]
                created = [await source.get(row["number"]) for row in rows]
                wanted = {item.get("correlation_id") or None for item in DEMO_INCIDENTS}
                got = {i.correlation_id or None for i in created if i}
                report("seed check", len(created) == 7 and got == wanted,
                       f"{len(created)} incidents on {base}, correlation ids match DEMO_INCIDENTS: {got == wanted}")
            except Exception as exc:
                report("seed check", False, repr(exc))
                return

            # 2. first sync
            r1 = await quiet_sync(worker)
            report("first sync", r1.error is None and r1.inserted == 7,
                   f"inserted={r1.inserted} updated={r1.updated} error={r1.error}")

            # 3. re-sync inserts nothing
            r2 = await quiet_sync(worker)
            report("re-sync", r2.error is None and r2.inserted == 0,
                   f"inserted={r2.inserted} unchanged={r2.unchanged} error={r2.error}")

            # 4. a PATCH shows up as exactly one update (timestamps have 1 s resolution)
            await asyncio.sleep(1.1)
            target = created[0]
            patched = await admin.patch(f"/api/now/table/incident/{target.sys_id}",
                                        json={"short_description": "drill: patched on the mock"})
            patched.raise_for_status()
            r3 = await quiet_sync(worker)
            stored = store.get_incident(target.number)
            report("update", r3.error is None and r3.updated == 1 and r3.inserted == 0
                   and stored is not None and stored.short_description == "drill: patched on the mock",
                   f"updated={r3.updated} inserted={r3.inserted} error={r3.error}")

            # 5. outage: breaker opens, nothing is lost or advanced
            cursor_before = store.get_cursor(source.name)
            await chaos(hard_down=True)
            runs = [await quiet_sync(worker) for _ in range(4)]
            snap = source.breaker_snapshot()
            cursor_after = store.get_cursor(source.name)
            report("outage", snap["state"] == "OPEN" and all(r.error for r in runs)
                   and cursor_after == cursor_before and cursor_before is not None,
                   f"breaker={snap['state']} failed_runs={sum(1 for r in runs if r.error)}/4 "
                   f"cursor_unchanged={cursor_after == cursor_before}")

            # 6. recovery: reset the mock, wait out the breaker's retry_after, sync cleanly
            await chaos(reset=True)
            await asyncio.sleep(snap["retry_after_seconds"] + 0.2)
            r4 = await quiet_sync(worker)
            snap = source.breaker_snapshot()
            report("recovery", r4.error is None and snap["state"] == "CLOSED",
                   f"breaker={snap['state']} fetched={r4.fetched} error={r4.error}")
    finally:
        if source is not None:
            await source.aclose()
        stop(mock)


async def drill_console(tmp: Path) -> None:
    port, mock_port = free_port(), free_port()
    log = tmp / "serve.log"
    env = child_env({"BRIDGE_DB_PATH": str(tmp / "console.db"),
                     "BRIDGE_AUDIT_PATH": str(tmp / "console-audit.jsonl"),
                     "BRIDGE_POLL_INTERVAL_SECONDS": "300"})
    proc = start(["-m", "digital_bridge", "serve", "--with-mock", "--port", str(port),
                  "--mock-port", str(mock_port)], env, log)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as console:
            async def seven():
                rows = (await console.get("/api/incidents")).json()
                return rows if len(rows) == 7 else None

            rows = await wait_until(seven, "console", proc, log)
            again = (await console.post("/api/sync")).json()
            status = (await console.get("/api/status")).json()
            ok = (len(rows) == 7 and again["error"] is None and again["inserted"] == 0
                  and status["breaker"]["state"] == "CLOSED")
            report("console", ok, f"{len(rows)} incidents in the feed, second sync inserted="
                   f"{again['inserted']}, breaker={status['breaker']['state']}")
    except Exception as exc:
        report("console", False, str(exc))
    finally:
        stop(proc)


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="digital-bridge-drill-") as raw:
        tmp = Path(raw)
        try:
            await drill_sync(tmp)
        except Exception as exc:
            report("drill", False, str(exc))
        await drill_console(tmp)
    print(f"\n{'FAIL' if FAILURES else 'PASS'}: {len(FAILURES)} step(s) failed"
          + (f" ({', '.join(FAILURES)})" if FAILURES else ""))
    return 1 if FAILURES else 0


def _on_sigterm(signum, frame):
    raise KeyboardInterrupt  # unwinds through the `finally` blocks that kill the children


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nFAIL: interrupted", file=sys.stderr)
        sys.exit(130)
