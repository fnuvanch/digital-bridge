import sqlite3
from datetime import datetime, timedelta, timezone

from digital_bridge.models import Incident
from digital_bridge.store import BridgeStore, StoredIncident, UpsertResult

T0 = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)


def make(n: int, updated_at: datetime = T0, **kw) -> Incident:
    base = dict(source="servicenow", sys_id=f"{n:032d}", number=f"INC{n:07d}",
                short_description=f"incident {n}", state="2", state_label="In Progress",
                active=True, updated_at=updated_at)
    return Incident(**{**base, **kw})


def test_insert_then_unchanged_then_updated(tmp_path):
    store = BridgeStore(tmp_path / "bridge.db")
    batch = [make(1), make(2)]
    assert store.upsert_incidents(batch) == UpsertResult(2, 0, 0)
    assert store.upsert_incidents(batch) == UpsertResult(0, 0, 2)
    newer = [make(1, T0 + timedelta(minutes=5), short_description="changed"), make(2)]
    assert store.upsert_incidents(newer) == UpsertResult(0, 1, 1)
    assert store.get_incident("INC0000001").short_description == "changed"


def test_stale_incoming_row_does_not_overwrite_newer(tmp_path):
    store = BridgeStore(tmp_path / "bridge.db")
    store.upsert_incidents([make(1, T0 + timedelta(hours=1), short_description="new")])
    stale = make(1, T0, short_description="old")
    assert store.upsert_incidents([stale]) == UpsertResult(0, 0, 1)
    got = store.get_incident("INC0000001")
    assert got.short_description == "new"
    assert got.updated_at == T0 + timedelta(hours=1)


def test_update_keeps_pipeline_status_and_first_seen(tmp_path):
    db = tmp_path / "bridge.db"
    store = BridgeStore(db)
    store.upsert_incidents([make(1)])
    first = store.get_incident("INC0000001")
    assert first.pipeline_status == "new"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE incidents SET pipeline_status = 'triaged'")
    store.upsert_incidents([make(1, T0 + timedelta(minutes=1), short_description="v2")])
    after = store.get_incident("INC0000001")
    assert after.short_description == "v2"
    assert after.pipeline_status == "triaged"
    assert after.first_seen_at == first.first_seen_at
    assert after.last_synced_at >= first.last_synced_at
    # unchanged re-sync also leaves status alone
    store.upsert_incidents([make(1, T0 + timedelta(minutes=1), short_description="v2")])
    assert store.get_incident("INC0000001").pipeline_status == "triaged"


def test_cursor_roundtrip_is_aware_utc(tmp_path):
    store = BridgeStore(tmp_path / "bridge.db")
    assert store.get_cursor("servicenow") is None
    cur = datetime(2026, 12, 8, 9, 15, 2, tzinfo=timezone.utc)
    store.set_cursor("servicenow", cur)
    got = store.get_cursor("servicenow")
    assert got == cur and got.tzinfo is not None and got.utcoffset() == timedelta(0)
    store.set_cursor("servicenow", cur + timedelta(seconds=1))
    assert store.get_cursor("servicenow") == cur + timedelta(seconds=1)


def test_list_newest_first_and_get_by_number(tmp_path):
    store = BridgeStore(tmp_path / "nested" / "dir" / "bridge.db")
    store.upsert_incidents([make(1, T0), make(2, T0 + timedelta(hours=2)), make(3, T0 + timedelta(hours=1))])
    listed = store.list_incidents()
    assert [i.number for i in listed] == ["INC0000002", "INC0000003", "INC0000001"]
    assert all(isinstance(i, StoredIncident) for i in listed)
    assert all(i.updated_at.tzinfo is not None and i.first_seen_at.tzinfo is not None
               and i.last_synced_at.tzinfo is not None for i in listed)
    assert len(store.list_incidents(limit=2)) == 2
    assert store.get_incident("INC0000003").sys_id == make(3).sys_id
    assert store.get_incident("INC9999999") is None


def test_wal_mode_enabled(tmp_path):
    db = tmp_path / "bridge.db"
    BridgeStore(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
