import asyncio
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from digital_bridge.resilience import CircuitBreakerOpenError, TransientUpstreamError
from digital_bridge.sources.servicenow import ServiceNowAuthError, ServiceNowSource
from mock_servicenow.seed import DEMO_INCIDENTS
from mock_servicenow.server import create_app

USER, PASSWORD = "t-user", "t-pass"
T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)
T1, T2 = T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)


def stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def make_source(app, *, password=PASSWORD, page_size=50, **kwargs):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://snow")
    return ServiceNowSource("http://snow", USER, password, page_size=page_size,
                            retry_base_delay=0, client=client, **kwargs)


@pytest.fixture
async def make():
    sources = []

    def factory(seed=None, **kwargs):
        app = create_app(USER, PASSWORD, seed=seed)
        src = make_source(app, **kwargs)
        sources.append(src)
        return app, src

    yield factory
    for src in sources:
        await src.aclose()


def seed_at(n, when, prefix="inc"):
    return [{"short_description": f"{prefix} {i}", "sys_updated_on": stamp(when)} for i in range(n)]


async def test_pages_through_everything(make):
    _, src = make(seed_at(60, T0) + seed_at(60, T1), page_size=50)
    page = await src.list_changed_since(T0)
    assert len(page.incidents) == 120 and len({i.sys_id for i in page.incidents}) == 120
    assert page.next_cursor == max(i.updated_at for i in page.incidents) == T1


async def test_same_second_across_pages_not_skipped(make):
    _, src = make(seed_at(75, T0), page_size=50)
    assert len((await src.list_changed_since(T0)).incidents) == 75


async def test_cursor_filters_older(make):
    seed = [{"short_description": "old", "sys_updated_on": stamp(T0)},
            {"short_description": "new", "sys_updated_on": stamp(T2)}]
    _, src = make(seed)
    page = await src.list_changed_since(T1)
    assert [i.short_description for i in page.incidents] == ["new"]
    assert page.next_cursor == T2


async def test_empty_result_has_no_cursor(make):
    _, src = make()
    page = await src.list_changed_since(T0)
    assert page.incidents == [] and page.next_cursor is None


async def test_maps_fields_into_incident(make):
    _, src = make(DEMO_INCIDENTS)
    page = await src.list_changed_since(T0 - timedelta(days=3650))
    assert len(page.incidents) == len(DEMO_INCIDENTS)
    plant = next(i for i in page.incidents if i.correlation_id == "INC-2026-0891")
    assert plant.source == "servicenow" and plant.assignment_group == "Plant Operations"
    assert plant.cmdb_ci == "AV-BLOWER-400HZ" and plant.priority == 1 and plant.active is True
    it = next(i for i in page.incidents if i.assignment_group == "Network Operations")
    assert it.correlation_id is None and it.cmdb_ci is None


async def test_retries_through_two_429s(make):
    app, src = make(seed_at(3, T0))
    app.state.snow.chaos.fail_next_429 = 2
    assert len((await src.list_changed_since(T0)).incidents) == 3
    assert src.breaker_snapshot()["state"] == "CLOSED"


async def test_hard_down_opens_breaker(make):
    app, src = make(seed_at(3, T0))
    app.state.snow.chaos.hard_down = True
    for _ in range(3):
        with pytest.raises(TransientUpstreamError):
            await src.list_changed_since(T0)
    with pytest.raises(CircuitBreakerOpenError):
        await src.list_changed_since(T0)
    assert src.breaker_snapshot()["state"] == "OPEN"


async def test_bad_password_is_auth_error_and_breaker_stays_closed():
    app = create_app(USER, PASSWORD, seed=seed_at(1, T0))
    src = make_source(app, password="wrong")
    try:
        for _ in range(4):
            with pytest.raises(ServiceNowAuthError):
                await src.list_changed_since(T0)
        assert src.breaker_snapshot()["state"] == "CLOSED"
        assert src.breaker_snapshot()["consecutive_failures"] == 0
    finally:
        await src.aclose()


async def test_other_4xx_raises_http_status_error_and_is_not_counted(make):
    _, src = make()
    with pytest.raises(httpx.HTTPStatusError):
        await src._request("GET", params={"sysparm_query": "bogus=1"})  # mock answers 400
    assert src.breaker_snapshot()["consecutive_failures"] == 0


async def test_get_by_number_and_missing_returns_none(make):
    _, src = make(seed_at(3, T0))
    found = await src.get("INC0010002")
    assert found is not None and found.number == "INC0010002" and found.short_description == "inc 1"
    assert await src.get("INC9999999") is None


async def test_create_returns_incident(make):
    _, src = make()
    created = await src.create({"short_description": "fresh", "category": "software"})
    assert created.short_description == "fresh" and created.number.startswith("INC")
    assert (await src.get(created.number)).sys_id == created.sys_id


async def test_name_and_aclose_closes_owned_client(make):
    _, src = make()
    assert src.name == "servicenow"
    owned = ServiceNowSource("http://snow", USER, PASSWORD)
    await owned.aclose()


@pytest.mark.parametrize("bad", ["INC0010001^active=true", "", "a b", "INC\n1", "x" * 41])
async def test_get_rejects_malformed_number_without_any_request(bad):
    app = create_app(USER, PASSWORD, seed=seed_at(1, T0))
    seen = []

    async def record(request):
        seen.append(request)

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://snow",
                               event_hooks={"request": [record]})
    src = ServiceNowSource("http://snow", USER, PASSWORD, retry_base_delay=0, client=client)
    try:
        with pytest.raises(ValueError):
            await src.get(bad)
        assert seen == []
        assert src.breaker_snapshot()["consecutive_failures"] == 0
        assert (await src.get("INC0010001")).number == "INC0010001"
        assert len(seen) == 1
    finally:
        await src.aclose()


def hooked_source(app, on_request=None, on_response=None, page_size=50):
    hooks = {"request": [on_request] if on_request else [], "response": [on_response] if on_response else []}
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://snow", event_hooks=hooks)
    return ServiceNowSource("http://snow", USER, PASSWORD, page_size=page_size, retry_base_delay=0, client=client)


async def test_row_updated_mid_paging_not_lost():
    seed = [{"short_description": f"r{i}", "sys_updated_on": stamp(T0 + timedelta(seconds=i))} for i in range(120)]
    app = create_app(USER, PASSWORD, seed=seed)
    original = {r["sys_id"] for r in app.state.snow.incidents.values()}
    moved = {}
    served = []

    async def after_response(response):
        served.append(1)
        if len(served) == 1:  # page 1 was just served: touch one of its rows
            await response.aread()
            sys_id = response.json()["result"][10]["sys_id"]
            moved["id"], moved["at"] = sys_id, T0 + timedelta(seconds=1000)
            app.state.snow.incidents[sys_id]["sys_updated_on"] = stamp(moved["at"])

    src = hooked_source(app, on_response=after_response)
    try:
        page = await src.list_changed_since(T0)
    finally:
        await src.aclose()
    got = {i.sys_id: i for i in page.incidents}
    assert set(got) == original and len(page.incidents) == 120
    assert got[moved["id"]].updated_at == moved["at"]
    assert page.next_cursor == moved["at"]


async def test_no_request_uses_offset_and_group_is_drained_by_key():
    app = create_app(USER, PASSWORD, seed=seed_at(75, T0))
    queries = []

    async def on_request(request):
        assert "sysparm_offset" not in request.url.params
        queries.append(request.url.params["sysparm_query"])

    src = hooked_source(app, on_request=on_request)
    try:
        assert len((await src.list_changed_since(T0)).incidents) == 75
    finally:
        await src.aclose()
    assert any("sys_id>" in q and f"sys_updated_on={stamp(T0)}" in q for q in queries)


def _stripping_source(rewrite, page_size=2):
    """Source over a mock whose query is rewritten, simulating an instance that mis-evaluates it."""
    seed = [{"short_description": f"r{i}", "sys_updated_on": stamp(T0)} for i in range(4)]
    app = create_app(USER, PASSWORD, seed=seed)

    async def mangle(request):
        query = request.url.params["sysparm_query"]
        request.url = request.url.copy_with(params={**dict(request.url.params), "sysparm_query": rewrite(query)})

    return hooked_source(app, on_request=mangle, page_size=page_size)


async def test_drain_raises_when_sys_id_keyset_makes_no_progress():
    src = _stripping_source(lambda q: re.sub(r"\^sys_id>[^^]*", "", q))
    try:
        with pytest.raises(TransientUpstreamError, match="progress"):
            await asyncio.wait_for(src.list_changed_since(T0 - timedelta(hours=1)), timeout=10)
    finally:
        await src.aclose()


async def test_timestamp_paging_raises_when_stamp_does_not_advance():
    src = _stripping_source(lambda q: q.replace("sys_updated_on>2", "sys_updated_on>=2"))
    try:
        with pytest.raises(TransientUpstreamError, match="progress"):
            await asyncio.wait_for(src.list_changed_since(T0 - timedelta(hours=1)), timeout=10)
    finally:
        await src.aclose()
