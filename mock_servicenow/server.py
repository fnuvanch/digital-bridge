"""Offline imitation of the slice of ServiceNow's Table API the bridge uses."""
from __future__ import annotations

import asyncio
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from digital_bridge.models import format_snow_datetime, parse_snow_datetime

TABLE = "/api/now/table/incident"
REFERENCE_FIELDS = ("assignment_group", "cmdb_ci")
SYSTEM_FIELDS = ("sys_id", "number", "sys_created_on", "sys_updated_on")
_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_SNOW_DT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SnowError(Exception):
    def __init__(self, status: int, message: str, headers: dict[str, str] | None = None):
        self.status, self.message, self.headers = status, message, headers


@dataclass
class Chaos:
    fail_next_429: int = 0
    fail_next_503: int = 0
    latency_ms: int = 0
    hard_down: bool = False
    fail_after_requests: int | None = None  # table requests still allowed before hard_down


@dataclass
class SnowState:
    clock: Callable[[], datetime]
    incidents: dict[str, dict] = field(default_factory=dict)
    refs: dict[tuple[str, str], str] = field(default_factory=dict)
    next_number: int = 10001
    chaos: Chaos = field(default_factory=Chaos)

    def now(self) -> str:
        return format_snow_datetime(self.clock())

    def reference(self, kind: str, name: str) -> dict[str, str]:
        """Same name under the same field always resolves to the same sys_id."""
        return {"sys_id": self.refs.setdefault((kind, name), uuid.uuid4().hex), "name": name}

    def apply_fields(self, record: dict, fields: dict) -> None:
        for key, value in fields.items():
            if key in SYSTEM_FIELDS:
                continue
            if key in REFERENCE_FIELDS and value not in (None, ""):
                record[key] = self.reference(key, str(value))
            elif isinstance(value, bool):
                record[key] = "true" if value else "false"
            else:
                record[key] = "" if value is None else str(value)

    def insert(self, fields: dict, honour_timestamps: bool = False) -> dict:
        now = self.now()
        record = {"sys_id": uuid.uuid4().hex, "number": f"INC{self.next_number:07d}",
                  "state": "1", "active": "true", "sys_created_on": now, "sys_updated_on": now}
        self.next_number += 1
        self.apply_fields(record, fields)
        if honour_timestamps:
            for key in ("sys_created_on", "sys_updated_on"):
                if fields.get(key):
                    parse_snow_datetime(str(fields[key]))
                    record[key] = str(fields[key])
        self.incidents[record["sys_id"]] = record
        return record


def _resolve(record: dict, name: str) -> str:
    """Flat string value of a field, following the ``.name`` dot-walk and bare references."""
    base, _, sub = name.partition(".")
    value = record.get(base, "")
    if isinstance(value, dict):
        return value["name"] if sub == "name" else value["sys_id"] if not sub else ""
    return value if not sub else ""


def _project(record: dict, fields: list[str] | None) -> dict[str, str]:
    names = fields if fields else list(record)
    return {name: _resolve(record, name) for name in names}


def _parse_query(query: str | None) -> tuple[list[Callable[[dict], bool]], list[str]]:
    filters: list[Callable[[dict], bool]] = []
    order: list[str] = []
    for term in (query.split("^") if query else []):
        if term.startswith("ORDERBY") and not term.startswith("ORDERBYDESC"):
            name = term[len("ORDERBY"):]
            if not _FIELD_NAME.match(name):
                raise SnowError(400, f"Unsupported ORDERBY field: {name!r}")
            order.append(name)
        elif term == "active=true":
            filters.append(lambda r: r.get("active") == "true")
        elif term.startswith("number=") and len(term) > len("number="):
            wanted = term[len("number="):]
            filters.append(lambda r, w=wanted: r.get("number") == w)
        elif term.startswith("sys_id>") and not term.startswith("sys_id>=") and len(term) > len("sys_id>"):
            floor = term[len("sys_id>"):]
            filters.append(lambda r, f=floor: r.get("sys_id", "") > f)
        elif term.startswith("sys_updated_on="):
            raw = term[len("sys_updated_on="):]
            if not _SNOW_DT.match(raw):
                raise SnowError(400, f"Invalid datetime in query term: {term!r}")
            filters.append(lambda r, v=raw: r.get("sys_updated_on") == v)
        elif term.startswith("sys_updated_on>"):
            inclusive = term.startswith("sys_updated_on>=")
            raw = term[len("sys_updated_on>=" if inclusive else "sys_updated_on>"):]
            try:
                if not _SNOW_DT.match(raw):
                    raise ValueError(raw)
                bound = parse_snow_datetime(raw)
            except ValueError:
                raise SnowError(400, f"Invalid datetime in query term: {term!r}") from None
            if inclusive:
                filters.append(lambda r, b=bound: parse_snow_datetime(r["sys_updated_on"]) >= b)
            else:
                filters.append(lambda r, b=bound: parse_snow_datetime(r["sys_updated_on"]) > b)
        else:
            raise SnowError(400, f"Unsupported query term: {term!r}")
    return filters, order


def _check_table_params(request: Request) -> None:
    """The mock only models display_value=false and exclude_reference_link=true."""
    params = request.query_params
    if params.get("sysparm_display_value", "false") != "false":
        raise SnowError(400, "Only sysparm_display_value=false is supported")
    if params.get("sysparm_exclude_reference_link", "true") != "true":
        raise SnowError(400, "Only sysparm_exclude_reference_link=true is supported")


def _field_list(raw: str | None) -> list[str] | None:
    names = [n.strip() for n in raw.split(",") if n.strip()] if raw else []
    for name in names:
        if not _FIELD_NAME.match(name):
            raise SnowError(400, f"Invalid field name: {name!r}")
    return names or None


def _non_negative(request: Request, key: str, default: int) -> int:
    raw = request.query_params.get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SnowError(400, f"{key} must be an integer") from None
    if value < 0:
        raise SnowError(400, f"{key} must not be negative")
    return value


class ChaosBody(BaseModel):
    fail_next_429: int | None = Field(default=None, ge=0)
    fail_next_503: int | None = Field(default=None, ge=0)
    latency_ms: int | None = Field(default=None, ge=0)
    hard_down: bool | None = None
    fail_after_requests: int | None = Field(default=None, ge=0)
    reset: bool = False


def create_app(username: str, password: str, seed: list[dict] | None = None,
               clock: Callable[[], datetime] = utcnow) -> FastAPI:
    if not username or not password:
        raise ValueError("create_app requires a non-empty username and password")
    app = FastAPI(title="Mock ServiceNow", docs_url=None, redoc_url=None, openapi_url=None)
    state = SnowState(clock=clock)
    app.state.snow = state
    basic = HTTPBasic(auto_error=False)

    @app.exception_handler(SnowError)
    async def _snow_error(_: Request, exc: SnowError) -> JSONResponse:
        return JSONResponse({"error": {"message": exc.message}}, status_code=exc.status, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": {"message": "Invalid request body"}}, status_code=400)

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": {"message": str(exc.detail)}}, status_code=exc.status_code)

    def authenticate(credentials: HTTPBasicCredentials | None = Depends(basic)) -> None:
        ok = credentials is not None and (
            secrets.compare_digest(credentials.username.encode(), username.encode())
            & secrets.compare_digest(credentials.password.encode(), password.encode()))
        if not ok:
            raise SnowError(401, "User Not Authenticated", {"WWW-Authenticate": "Basic"})

    async def table_chaos(_: None = Depends(authenticate)) -> None:
        chaos = state.chaos
        if chaos.fail_after_requests is not None:
            if chaos.fail_after_requests <= 0:
                chaos.fail_after_requests = None
                chaos.hard_down = True
            else:
                chaos.fail_after_requests -= 1
        if chaos.hard_down:
            raise SnowError(503, "Service Unavailable")
        if chaos.latency_ms:
            await asyncio.sleep(chaos.latency_ms / 1000)
        if chaos.fail_next_429 > 0:
            chaos.fail_next_429 -= 1
            raise SnowError(429, "Too Many Requests", {"Retry-After": "1"})
        if chaos.fail_next_503 > 0:
            chaos.fail_next_503 -= 1
            raise SnowError(503, "Service Unavailable")

    async def json_object(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise SnowError(400, "Request body must be JSON") from None
        if not isinstance(body, dict):
            raise SnowError(400, "Request body must be a JSON object")
        return body

    def find(sys_id: str) -> dict:
        record = state.incidents.get(sys_id)
        if record is None:
            raise SnowError(404, "No Record found")
        return record

    @app.get(TABLE, dependencies=[Depends(table_chaos)])
    async def list_incidents(request: Request) -> dict:
        _check_table_params(request)
        filters, order = _parse_query(request.query_params.get("sysparm_query"))
        fields = _field_list(request.query_params.get("sysparm_fields"))
        limit = _non_negative(request, "sysparm_limit", 10000)
        offset = _non_negative(request, "sysparm_offset", 0)
        rows = [r for r in state.incidents.values() if all(f(r) for f in filters)]
        if order:
            rows.sort(key=lambda r: tuple(_resolve(r, name) for name in order))
        return {"result": [_project(r, fields) for r in rows[offset:offset + limit]]}

    @app.get(TABLE + "/{sys_id}", dependencies=[Depends(table_chaos)])
    async def get_incident(sys_id: str, request: Request) -> dict:
        _check_table_params(request)
        fields = _field_list(request.query_params.get("sysparm_fields"))
        return {"result": _project(find(sys_id), fields)}

    @app.post(TABLE, status_code=201, dependencies=[Depends(table_chaos)])
    async def create_incident(request: Request) -> dict:
        record = state.insert(await json_object(request))
        return {"result": _project(record, None)}

    @app.patch(TABLE + "/{sys_id}", dependencies=[Depends(table_chaos)])
    async def update_incident(sys_id: str, request: Request) -> dict:
        record = find(sys_id)
        body = await json_object(request)
        state.apply_fields(record, body)
        record["sys_updated_on"] = state.now()
        return {"result": _project(record, None)}

    @app.post("/admin/chaos", dependencies=[Depends(authenticate)])
    async def set_chaos(body: ChaosBody) -> dict:
        if body.reset:
            state.chaos = Chaos()
        for name in ("fail_next_429", "fail_next_503", "latency_ms", "hard_down",
                     "fail_after_requests"):
            value = getattr(body, name)
            if value is not None:
                setattr(state.chaos, name, value)
        return {"result": {k: str(v).lower() if isinstance(v, bool) else str(v)
                           for k, v in vars(state.chaos).items() if v is not None}}

    for item in seed or []:
        state.insert(item, honour_timestamps=True)
    return app
