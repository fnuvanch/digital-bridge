"""Console API and static feed. Read endpoints only touch the local store and in-memory state,
so they keep answering while ServiceNow is down."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from digital_bridge.sources.base import IncidentSource
from digital_bridge.store import BridgeStore
from digital_bridge.sync import SyncWorker

STATIC = Path(__file__).parent / "static"


def create_console_app(store: BridgeStore, worker: SyncWorker, source: IncidentSource,
                       poll_interval_seconds: float, *, run_loop: bool = False) -> FastAPI:
    """Build the console. ``run_loop=True`` runs the background sync loop for the app's lifespan
    and closes the source on shutdown; tests leave it off and drive ``worker`` directly."""

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not run_loop:
            yield
            return
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run_forever(poll_interval_seconds, stop))
        try:
            yield
        finally:
            stop.set()
            try:
                await task
            finally:
                await source.aclose()

    app = FastAPI(title="Digital Bridge Console", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)

    @app.get("/api/incidents")
    async def incidents(limit: int = Query(100, ge=1, le=500)) -> list[dict]:
        rows = await asyncio.to_thread(store.list_incidents, limit)
        return jsonable_encoder(rows)

    @app.get("/api/status")
    async def status() -> dict:
        return jsonable_encoder({
            "source": source.name,
            "breaker": source.breaker_snapshot(),
            "last_sync": worker.last_report,
            "poll_interval_seconds": poll_interval_seconds,
        })

    @app.post("/api/sync")
    async def sync() -> dict:
        return jsonable_encoder(await worker.run_once())

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
