"""Normalised incident record shared by every later component."""
from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel

SNOW_DT_FORMAT = "%Y-%m-%d %H:%M:%S"

INCIDENT_STATES: dict[str, str] = {
    "1": "New",
    "2": "In Progress",
    "3": "On Hold",
    "6": "Resolved",
    "7": "Closed",
    "8": "Canceled",
}

SNOW_INCIDENT_FIELDS: tuple[str, ...] = (
    "sys_id", "number", "short_description", "description", "priority", "state",
    "category", "assignment_group.name", "cmdb_ci.name", "correlation_id",
    "active", "sys_updated_on",
)


def parse_snow_datetime(value: str) -> datetime:
    """Parse a ServiceNow UTC timestamp into an aware UTC datetime."""
    return datetime.strptime(value, SNOW_DT_FORMAT).replace(tzinfo=timezone.utc)


def format_snow_datetime(dt: datetime) -> str:
    """Format an aware datetime as a ServiceNow UTC timestamp."""
    return dt.astimezone(timezone.utc).strftime(SNOW_DT_FORMAT)


def _opt(record: dict[str, str], key: str) -> str | None:
    """Missing keys and empty strings both mean 'no value'."""
    value = record.get(key)
    return value if value else None


class Incident(BaseModel):
    source: str
    sys_id: str
    number: str
    short_description: str
    description: str | None = None
    priority: int | None = None
    state: str
    state_label: str
    category: str | None = None
    assignment_group: str | None = None
    cmdb_ci: str | None = None
    correlation_id: str | None = None
    active: bool
    updated_at: datetime

    @classmethod
    def from_servicenow(cls, record: dict[str, str]) -> Incident:
        """Build an Incident from a ServiceNow Table API record.

        Missing required keys raise pydantic.ValidationError.
        """
        state = record.get("state")
        updated = record.get("sys_updated_on")
        return cls(
            source="servicenow",
            sys_id=record.get("sys_id"),
            number=record.get("number"),
            short_description=record.get("short_description"),
            description=_opt(record, "description"),
            priority=_opt(record, "priority"),
            state=state,
            state_label=INCIDENT_STATES.get(state, f"Unknown ({state})") if state else None,
            category=_opt(record, "category"),
            assignment_group=_opt(record, "assignment_group.name"),
            cmdb_ci=_opt(record, "cmdb_ci.name"),
            correlation_id=_opt(record, "correlation_id"),
            active=record.get("active", "").strip().lower() == "true" if "active" in record else None,
            updated_at=parse_snow_datetime(updated) if updated else None,
        )
