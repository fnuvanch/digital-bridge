from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from digital_bridge.models import Incident, format_snow_datetime, parse_snow_datetime

RECORD = {"sys_id": "a" * 32, "number": "INC0010001", "short_description": "AV-RACK-1 blower tripped",
          "description": "", "priority": "1", "state": "2", "category": "manufacturing",
          "assignment_group.name": "Plant Operations", "cmdb_ci.name": "AV-BLOWER-400HZ",
          "correlation_id": "INC-2026-0891", "active": "true", "sys_updated_on": "2026-12-08 09:15:02"}


def test_normalises_servicenow_record():
    i = Incident.from_servicenow(RECORD)
    assert i.source == "servicenow"
    assert i.priority == 1 and i.state_label == "In Progress" and i.active is True
    assert i.assignment_group == "Plant Operations" and i.correlation_id == "INC-2026-0891"
    assert i.updated_at == datetime(2026, 12, 8, 9, 15, 2, tzinfo=timezone.utc)


def test_empty_strings_become_none():
    r = {**RECORD, "description": "", "correlation_id": "", "priority": ""}
    del r["cmdb_ci.name"]
    i = Incident.from_servicenow(r)
    assert i.description is None and i.correlation_id is None and i.priority is None and i.cmdb_ci is None


def test_unknown_state_keeps_code():
    assert Incident.from_servicenow({**RECORD, "state": "42"}).state_label == "Unknown (42)"


def test_datetime_roundtrip_is_utc():
    cet = datetime(2026, 12, 8, 10, 15, 2, tzinfo=timezone(timedelta(hours=1)))
    assert format_snow_datetime(cet) == "2026-12-08 09:15:02"
    assert parse_snow_datetime("2026-12-08 09:15:02").utcoffset() == timedelta(0)


def test_active_false_string_is_false():
    assert Incident.from_servicenow({**RECORD, "active": "false"}).active is False


@pytest.mark.parametrize("key", ["sys_id", "number", "short_description", "state", "sys_updated_on"])
def test_missing_required_key_raises(key):
    r = dict(RECORD)
    del r[key]
    with pytest.raises(ValidationError):
        Incident.from_servicenow(r)
