"""``python -m digital_bridge serve [--with-mock]``: run the sync loop and the local console."""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

from digital_bridge.audit import AuditLog
from digital_bridge.config import ConfigError, Settings, load_settings
from digital_bridge.console.app import create_console_app
from digital_bridge.models import format_snow_datetime
from digital_bridge.sources.servicenow import ServiceNowSource
from digital_bridge.store import BridgeStore
from digital_bridge.sync import SyncWorker
from mock_servicenow.seed import DEMO_INCIDENTS
from mock_servicenow.server import create_app

MOCK_HOST, MOCK_PORT = "127.0.0.1", 8410
DEMO_DB_PATH = "data/bridge-demo.db"
DEMO_AUDIT_PATH = "data/audit-demo.jsonl"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def dated_demo_incidents(now: datetime) -> list[dict]:
    """DEMO_INCIDENTS with ``sys_updated_on`` spread evenly over the last 48 hours."""
    n = len(DEMO_INCIDENTS)
    return [
        {**item, "sys_updated_on": format_snow_datetime(now - timedelta(hours=48 * (k + 0.5) / n))}
        for k, item in enumerate(DEMO_INCIDENTS)
    ]


def build_demo(env: Mapping[str, str], mock_port: int = MOCK_PORT) -> tuple[Settings, str, str]:
    """Settings pointing at the embedded mock, plus its random credentials."""
    username, password = f"demo-{secrets.token_urlsafe(6)}", secrets.token_urlsafe(16)
    demo_env = {k: v for k, v in env.items() if not k.startswith("SNOW_")}
    demo_env.setdefault("BRIDGE_DB_PATH", DEMO_DB_PATH)
    demo_env.setdefault("BRIDGE_AUDIT_PATH", DEMO_AUDIT_PATH)
    demo_env.update(SNOW_INSTANCE_URL=f"http://{MOCK_HOST}:{mock_port}",
                    SNOW_USERNAME=username, SNOW_PASSWORD=password)
    return load_settings(demo_env), username, password


def reset_demo_db(env: Mapping[str, str], settings: Settings) -> bool:
    """Start the demo from an empty store: each run's mock mints new sys_ids, so a kept store
    would fill with duplicates. Only the built-in demo path is ever removed, never a user's."""
    if env.get("BRIDGE_DB_PATH"):
        return False
    db = Path(settings.db_path)
    for path in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        path.unlink(missing_ok=True)
    return True


def warn_if_cleartext(instance_url: str) -> None:
    parts = urlsplit(instance_url)
    if parts.scheme == "http" and parts.hostname not in _LOOPBACK:
        where = parts.hostname + (f":{parts.port}" if parts.port else "")
        print(f"digital-bridge: WARNING: {where} is plain http; basic-auth credentials "
              "would be sent in cleartext. Use https.", file=sys.stderr)


async def serve(args: argparse.Namespace, settings: Settings, mock_app=None) -> None:
    source = ServiceNowSource(settings.snow_instance_url, settings.snow_username,
                              settings.snow_password, page_size=settings.page_size)
    store = BridgeStore(Path(settings.db_path))
    worker = SyncWorker(source, store, AuditLog(settings.audit_path),
                        lookback_days=settings.sync_lookback_days)
    app = create_console_app(store, worker, source, settings.poll_interval_seconds, run_loop=True,
                             allowed_hosts=["127.0.0.1", "localhost", args.host])
    console = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))

    mock = mock_task = None
    try:
        if mock_app is not None:
            mock = uvicorn.Server(uvicorn.Config(mock_app, host=MOCK_HOST, port=args.mock_port,
                                                 log_level="warning"))
            mock_task = asyncio.create_task(mock.serve())
            while not mock.started and not mock_task.done():  # first sync must find the mock listening
                await asyncio.sleep(0.05)
            if mock_task.done():
                await mock_task  # surfaces a bind failure
                return
        print(f"digital-bridge: console on http://{args.host}:{args.port}", file=sys.stderr)
        try:
            await console.serve()
        finally:
            if mock is not None:
                mock.should_exit = True
                await mock_task
    finally:
        # The console lifespan closes the source when it ran; aclose is safe to repeat.
        await source.aclose()


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="digital_bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("serve", help="run the sync loop and the local console")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8400)
    p.add_argument("--with-mock", action="store_true",
                   help=f"also run a seeded mock ServiceNow on {MOCK_HOST} (see --mock-port)")
    p.add_argument("--mock-port", type=int, default=MOCK_PORT,
                   help=f"port for the embedded mock (default {MOCK_PORT})")
    args = parser.parse_args(argv)

    mock_app = None
    try:
        if args.with_mock:
            settings, username, password = build_demo(env, args.mock_port)
            reset_demo_db(env, settings)
            mock_app = create_app(username, password, seed=dated_demo_incidents(datetime.now(timezone.utc)))
            print(f"digital-bridge: demo mock ServiceNow on {settings.snow_instance_url} "
                  f"(chaos: curl -u {username}:{password} -X POST -H 'content-type: application/json' "
                  f"-d '{{\"hard_down\": true}}' {settings.snow_instance_url}/admin/chaos)", file=sys.stderr)
        else:
            settings = load_settings(env)
    except ConfigError as exc:
        print(f"digital-bridge: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    warn_if_cleartext(settings.snow_instance_url)
    if args.host != "127.0.0.1":
        print(f"digital-bridge: WARNING: console on {args.host} has no authentication; "
              "anyone who can reach it can read incidents and trigger syncs.", file=sys.stderr)
    try:
        asyncio.run(serve(args, settings, mock_app))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
