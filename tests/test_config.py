from pathlib import Path

import pytest

from digital_bridge.config import ConfigError, load_settings

BASE = {"SNOW_INSTANCE_URL": "http://x/", "SNOW_USERNAME": "u", "SNOW_PASSWORD": "p"}


def test_missing_credentials_fail_closed():
    with pytest.raises(ConfigError, match="SNOW_PASSWORD"):
        load_settings({"SNOW_INSTANCE_URL": "http://x", "SNOW_USERNAME": "u"})


def test_error_names_every_missing_variable():
    with pytest.raises(ConfigError) as exc:
        load_settings({})
    for name in ("SNOW_INSTANCE_URL", "SNOW_USERNAME", "SNOW_PASSWORD"):
        assert name in str(exc.value)


def test_empty_value_counts_as_missing():
    with pytest.raises(ConfigError, match="SNOW_USERNAME"):
        load_settings({**BASE, "SNOW_USERNAME": ""})


def test_defaults():
    s = load_settings(BASE)
    assert s.snow_instance_url == "http://x"
    assert (s.poll_interval_seconds, s.sync_lookback_days, s.page_size) == (30.0, 7, 50)
    assert s.db_path == Path("data/bridge.db")
    assert s.audit_path == Path("data/audit.jsonl")


def test_overrides_from_env():
    s = load_settings(
        {
            **BASE,
            "BRIDGE_POLL_INTERVAL_SECONDS": "5",
            "BRIDGE_DB_PATH": "/tmp/b.db",
            "BRIDGE_AUDIT_PATH": "/tmp/a.jsonl",
            "BRIDGE_SYNC_LOOKBACK_DAYS": "3",
            "BRIDGE_PAGE_SIZE": "10",
        }
    )
    assert s.poll_interval_seconds == 5.0 and s.db_path == Path("/tmp/b.db")
    assert s.audit_path == Path("/tmp/a.jsonl")
    assert (s.sync_lookback_days, s.page_size) == (3, 10)


@pytest.mark.parametrize("name,value", [
    ("BRIDGE_POLL_INTERVAL_SECONDS", "0"), ("BRIDGE_POLL_INTERVAL_SECONDS", "0.5"),
    ("BRIDGE_POLL_INTERVAL_SECONDS", "-3"), ("BRIDGE_POLL_INTERVAL_SECONDS", "nan"),
    ("BRIDGE_POLL_INTERVAL_SECONDS", "inf"),
    ("BRIDGE_PAGE_SIZE", "0"), ("BRIDGE_PAGE_SIZE", "-1"), ("BRIDGE_PAGE_SIZE", "1001"),
    ("BRIDGE_SYNC_LOOKBACK_DAYS", "-1"), ("BRIDGE_SYNC_LOOKBACK_DAYS", "366"),
    ("BRIDGE_SYNC_LOOKBACK_DAYS", "999999999999"),
])
def test_out_of_range_settings_rejected(name, value):
    with pytest.raises(ConfigError, match=name):
        load_settings({**BASE, name: value})


@pytest.mark.parametrize("name,value,attr,expected", [
    ("BRIDGE_POLL_INTERVAL_SECONDS", "1", "poll_interval_seconds", 1.0),
    ("BRIDGE_PAGE_SIZE", "1", "page_size", 1),
    ("BRIDGE_PAGE_SIZE", "1000", "page_size", 1000),
    ("BRIDGE_SYNC_LOOKBACK_DAYS", "0", "sync_lookback_days", 0),
    ("BRIDGE_SYNC_LOOKBACK_DAYS", "365", "sync_lookback_days", 365),
])
def test_boundary_settings_accepted(name, value, attr, expected):
    assert getattr(load_settings({**BASE, name: value}), attr) == expected


@pytest.mark.parametrize("name", ["SNOW_INSTANCE_URL", "SNOW_USERNAME", "SNOW_PASSWORD"])
def test_whitespace_only_counts_as_missing(name):
    with pytest.raises(ConfigError, match=name):
        load_settings({**BASE, name: "   \t"})


def test_required_values_are_stripped():
    s = load_settings({"SNOW_INSTANCE_URL": " http://x/ ", "SNOW_USERNAME": " u ", "SNOW_PASSWORD": " p "})
    assert (s.snow_instance_url, s.snow_username, s.snow_password) == ("http://x", "u", "p")
