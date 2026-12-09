"""The contract every incident source implements."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from digital_bridge.models import Incident


@dataclass
class SyncPage:
    """Everything a source returned for one sync; ``next_cursor`` is None when nothing came back."""

    incidents: list[Incident]
    next_cursor: datetime | None


class IncidentSource(Protocol):
    name: str

    async def list_changed_since(self, cursor: datetime) -> SyncPage: ...

    async def get(self, number: str) -> Incident | None: ...

    def breaker_snapshot(self) -> dict: ...

    async def aclose(self) -> None: ...
