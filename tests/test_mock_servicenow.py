import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from digital_bridge.models import SNOW_INCIDENT_FIELDS, format_snow_datetime
from mock_servicenow.__main__ import main
from mock_servicenow.seed import DEMO_INCIDENTS
from mock_servicenow.server import create_app

AUTH = ("t-user", "t-pass")
TABLE = "/api/now/table/incident"
T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)
T1, T2 = T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def authed(app, auth=AUTH):
    c = TestClient(app)
    c.auth = auth
    return c


def snow(dt):
    return format_snow_datetime(dt)


@pytest.fixture
def clock():
    return FakeClock(T0)


@pytest.fixture
def app(clock):
    return create_app("t-user", "t-pass", clock=clock)


@pytest.fixture
def client(app):
    return authed(app)


@pytest.fixture
def client_noauth(app):
    return TestClient(app)


@pytest.fixture
def three(client, clock):
    """Three incidents created at T0, T1, T2 in Plant Operations."""
    for t, desc in ((T0, "a"), (T1, "b"), (T2, "c")):
        clock.now = t
        client.post(TABLE, json={"short_description": desc, "assignment_group": "Plant Operations"})
    return client


def test_requires_basic_auth(client_noauth):
    r = client_noauth.get(TABLE)
    assert r.status_code == 401
    assert r.json() == {"error": {"message": "User Not Authenticated"}}


def test_wrong_password_and_every_route_are_protected(app):
    bad = authed(app, ("t-user", "nope"))
    assert bad.get(TABLE).status_code == 401
    anon = TestClient(app)
    assert anon.get(f"{TABLE}/abc").status_code == 401
    assert anon.post(TABLE, json={}).status_code == 401
    assert anon.patch(f"{TABLE}/abc", json={}).status_code == 401
    assert anon.post("/admin/chaos", json={"reset": True}).status_code == 401


def test_create_app_fails_closed_without_credentials():
    with pytest.raises(ValueError):
        create_app("", "t-pass")
    with pytest.raises(ValueError):
        create_app("t-user", "")


def test_post_assigns_number_and_sys_id(client):
    resp = client.post(TABLE, json={"short_description": "x"})
    assert resp.status_code == 201
    r = resp.json()["result"]
    assert r["number"] == "INC0010001" and len(r["sys_id"]) == 32
    assert client.post(TABLE, json={"short_description": "y"}).json()["result"]["number"] == "INC0010002"


def test_post_stores_strings_and_reference_records(client, clock, app):
    r = client.post(TABLE, json={"short_description": "x", "priority": 2, "assignment_group": "Plant Operations",
                                 "cmdb_ci": "AV-BLOWER-400HZ"}).json()["result"]
    assert r["priority"] == "2" and r["active"] == "true"
    assert r["sys_created_on"] == r["sys_updated_on"] == snow(T0)
    stored = app.state.snow.incidents[r["sys_id"]]
    assert stored["assignment_group"]["name"] == "Plant Operations" and len(stored["assignment_group"]["sys_id"]) == 32
    # exclude_reference_link=true: a bare reference field is its sys_id string
    assert r["assignment_group"] == stored["assignment_group"]["sys_id"]
    assert all(isinstance(v, str) for v in r.values())


def test_get_one_and_404(client):
    created = client.post(TABLE, json={"short_description": "x"}).json()["result"]
    got = client.get(f"{TABLE}/{created['sys_id']}")
    assert got.status_code == 200 and got.json()["result"]["number"] == "INC0010001"
    missing = client.get(f"{TABLE}/{'0' * 32}")
    assert missing.status_code == 404
    assert "message" in missing.json()["error"]


def test_query_filters_orders_pages_and_dotwalks(three):
    r = three.get(TABLE, params={"sysparm_query": f"sys_updated_on>={snow(T1)}^ORDERBYsys_updated_on",
                                 "sysparm_fields": "number,assignment_group.name",
                                 "sysparm_limit": 1, "sysparm_offset": 1}).json()["result"]
    assert r == [{"number": "INC0010003", "assignment_group.name": "Plant Operations"}]


def test_strict_greater_than_and_orderby_tiebreak(client, clock):
    client.post(TABLE, json={"short_description": "a"})
    client.post(TABLE, json={"short_description": "b"})  # same timestamp as the first
    clock.now = T1
    client.post(TABLE, json={"short_description": "c"})
    q = {"sysparm_query": f"sys_updated_on>{snow(T0)}^ORDERBYsys_updated_on^ORDERBYsys_id", "sysparm_fields": "number"}
    assert client.get(TABLE, params=q).json()["result"] == [{"number": "INC0010003"}]
    ids = client.get(TABLE, params={"sysparm_query": "ORDERBYsys_updated_on^ORDERBYsys_id",
                                    "sysparm_fields": "sys_id"}).json()["result"]
    first_two = [i["sys_id"] for i in ids[:2]]
    assert first_two == sorted(first_two) and ids[2]["sys_id"] not in first_two


def test_number_equality_filter(three):
    q = {"sysparm_query": "number=INC0010002", "sysparm_fields": "number,short_description"}
    assert three.get(TABLE, params=q).json()["result"] == [{"number": "INC0010002", "short_description": "b"}]
    assert three.get(TABLE, params={"sysparm_query": "number=INC9999999"}).json()["result"] == []
    assert three.get(TABLE, params={"sysparm_query": "number="}).status_code == 400


def test_updated_on_equality_and_sys_id_greater_than(three, client, clock):
    clock.now = T1
    client.post(TABLE, json={"short_description": "d"})  # second row at T1
    q = {"sysparm_query": f"sys_updated_on={snow(T1)}^ORDERBYsys_id", "sysparm_fields": "sys_id,short_description"}
    both = client.get(TABLE, params=q).json()["result"]
    assert sorted(r["short_description"] for r in both) == ["b", "d"]
    first = both[0]["sys_id"]
    q["sysparm_query"] = f"sys_updated_on={snow(T1)}^sys_id>{first}^ORDERBYsys_id"
    assert [r["sys_id"] for r in client.get(TABLE, params=q).json()["result"]] == [both[1]["sys_id"]]
    assert client.get(TABLE, params={"sysparm_query": "sys_updated_on=2026-12-08 9:00:00"}).status_code == 400
    for bad in ("sys_id>", "sys_id>=abc"):
        assert client.get(TABLE, params={"sysparm_query": bad}).status_code == 400


def test_non_canonical_datetime_in_query_is_400(client):
    r = client.get(TABLE, params={"sysparm_query": "sys_updated_on>=2026-12-08 9:00:00"})
    assert r.status_code == 400  # not in SNOW_DT_FORMAT


def test_active_filter(client):
    client.post(TABLE, json={"short_description": "open"})
    client.post(TABLE, json={"short_description": "closed", "active": "false"})
    r = client.get(TABLE, params={"sysparm_query": "active=true", "sysparm_fields": "number"}).json()["result"]
    assert r == [{"number": "INC0010001"}]


def test_default_fields_and_projection_of_bridge_field_list(three):
    r = three.get(TABLE, params={"sysparm_fields": ",".join(SNOW_INCIDENT_FIELDS)}).json()["result"]
    assert len(r) == 3
    assert set(r[0]) == set(SNOW_INCIDENT_FIELDS)
    assert r[0]["active"] == "true" and r[0]["cmdb_ci.name"] == ""
    assert "sys_created_on" in three.get(TABLE).json()["result"][0]


def test_patch_bumps_updated_on(client, clock):
    created = client.post(TABLE, json={"short_description": "x"}).json()["result"]
    clock.now = T2
    resp = client.patch(f"{TABLE}/{created['sys_id']}", json={"state": "6", "active": "false", "cmdb_ci": "HYD-PTU-SYS1"})
    assert resp.status_code == 200
    r = resp.json()["result"]
    assert r["state"] == "6" and r["active"] == "false"
    assert r["sys_updated_on"] == snow(T2) and r["sys_created_on"] == snow(T0)
    got = client.get(f"{TABLE}/{created['sys_id']}", params={"sysparm_fields": "cmdb_ci.name,sys_updated_on"})
    assert got.json()["result"] == {"cmdb_ci.name": "HYD-PTU-SYS1", "sys_updated_on": snow(T2)}
    assert client.patch(f"{TABLE}/{'0' * 32}", json={"state": "6"}).status_code == 404


@pytest.mark.parametrize("query", ["priority=1", "sys_updated_on<=2026-12-08 09:00:00", "ORDERBYDESCsys_updated_on",
                                   "active=false", "ORDERBY", "sys_updated_on>=x"])
def test_unsupported_query_term_is_400(client, query):
    r = client.get(TABLE, params={"sysparm_query": query})
    assert r.status_code == 400 and "message" in r.json()["error"]


@pytest.mark.parametrize("params", [{"sysparm_display_value": "true"}, {"sysparm_display_value": "all"},
                                    {"sysparm_exclude_reference_link": "false"}])
def test_display_value_and_reference_link_params_are_strict(client, params):
    assert client.get(TABLE, params=params).status_code == 400


def test_accepted_adapter_params(three):
    r = three.get(TABLE, params={"sysparm_display_value": "false", "sysparm_exclude_reference_link": "true",
                                 "sysparm_fields": "number", "sysparm_limit": 50, "sysparm_offset": 0})
    assert r.status_code == 200 and len(r.json()["result"]) == 3


@pytest.mark.parametrize("params", [{"sysparm_limit": "abc"}, {"sysparm_limit": -1}, {"sysparm_offset": -1}])
def test_bad_paging_is_400(client, params):
    assert client.get(TABLE, params=params).status_code == 400


def test_chaos_429_then_recovers(client):
    assert client.post("/admin/chaos", json={"fail_next_429": 1}).status_code == 200
    assert client.get(TABLE).status_code == 429
    assert client.get(TABLE).status_code == 200


def test_chaos_503_then_recovers(client):
    client.post("/admin/chaos", json={"fail_next_503": 2})
    assert [client.get(TABLE).status_code for _ in range(3)] == [503, 503, 200]


def test_hard_down_until_reset(client):
    client.post("/admin/chaos", json={"hard_down": True})
    assert client.get(TABLE).status_code == 503
    assert client.get(TABLE).status_code == 503
    assert client.post("/admin/chaos", json={"reset": True}).status_code == 200  # admin route stays reachable
    assert client.get(TABLE).status_code == 200


def test_chaos_latency_applies_then_resets(client, monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("mock_servicenow.server.asyncio.sleep", fake_sleep)
    client.post("/admin/chaos", json={"latency_ms": 250})
    client.get(TABLE)
    assert slept == [0.25]
    client.post("/admin/chaos", json={"reset": True})
    client.get(TABLE)
    assert slept == [0.25]


def test_chaos_rejects_negative_counts(client):
    assert client.post("/admin/chaos", json={"fail_next_429": -1}).status_code == 400


def test_seed_inserted_like_posts_with_explicit_timestamps_honoured(clock):
    seeded = create_app("t-user", "t-pass", clock=clock, seed=[
        {"short_description": "old", "sys_updated_on": snow(T0 - timedelta(days=1)), "priority": "1"},
        {"short_description": "new", "assignment_group": "Plant Operations"},
    ])
    r = authed(seeded).get(TABLE, params={"sysparm_fields": "number,sys_updated_on,sys_created_on,active"}).json()["result"]
    assert [i["number"] for i in r] == ["INC0010001", "INC0010002"]
    assert r[0]["sys_updated_on"] == snow(T0 - timedelta(days=1)) and r[0]["sys_created_on"] == snow(T0)
    assert r[1]["sys_updated_on"] == snow(T0) and r[1]["active"] == "true"


def test_demo_seed_has_six_plant_and_one_it_incident():
    assert sum(1 for i in DEMO_INCIDENTS if i.get("correlation_id")) == 6 and len(DEMO_INCIDENTS) == 7


def test_demo_seed_content():
    plant = {i["correlation_id"]: i for i in DEMO_INCIDENTS if i.get("correlation_id")}
    assert set(plant) == {"INC-2026-0891", "INC-2026-0904", "INC-2026-0912", "INC-2026-0915",
                          "INC-2026-0840", "INC-2026-0920"}
    assert all(i["category"] == "manufacturing" and i["assignment_group"] == "Plant Operations" for i in plant.values())
    assert plant["INC-2026-0891"]["priority"] == "1" and plant["INC-2026-0891"]["cmdb_ci"] == "AV-BLOWER-400HZ"
    assert plant["INC-2026-0904"]["priority"] == "2" and plant["INC-2026-0915"]["priority"] == "3"
    assert plant["INC-2026-0912"]["short_description"].startswith("CFRP wing spar cure dwell overshoot")
    (it,) = [i for i in DEMO_INCIDENTS if not i.get("correlation_id")]
    assert it == {"short_description": "VPN concentrator dropping remote sessions", "category": "network",
                  "assignment_group": "Network Operations", "priority": "3"}
    assert not any("sys_updated_on" in i or "sys_created_on" in i for i in DEMO_INCIDENTS)


def test_demo_seed_loads_into_app(clock):
    r = authed(create_app("t-user", "t-pass", seed=DEMO_INCIDENTS, clock=clock)).get(TABLE)
    assert len(r.json()["result"]) == 7


def test_main_fails_closed_without_env(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--port", "8410"], env={})
    assert exc.value.code != 0
    assert "MOCK_SNOW_USERNAME" in capsys.readouterr().err


def test_python_dash_m_fails_closed_without_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOCK_SNOW_")}
    proc = subprocess.run([sys.executable, "-m", "mock_servicenow", "--port", "8410"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0 and "MOCK_SNOW_PASSWORD" in proc.stderr


def test_fail_after_requests_flips_to_hard_down(client):
    client.post("/admin/chaos", json={"fail_after_requests": 2})
    assert [client.get(TABLE).status_code for _ in range(4)] == [200, 200, 503, 503]
    assert client.post("/admin/chaos", json={"reset": True}).status_code == 200
    assert client.get(TABLE).status_code == 200


def test_fail_after_requests_rejects_negative(client):
    assert client.post("/admin/chaos", json={"fail_after_requests": -1}).status_code == 400
