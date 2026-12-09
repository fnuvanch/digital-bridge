"""ServiceNow Table API source: paged pulls, retries and a circuit breaker."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import httpx

from digital_bridge.models import SNOW_INCIDENT_FIELDS, Incident, format_snow_datetime
from digital_bridge.resilience import CircuitBreaker, TransientUpstreamError, retry_with_backoff
from digital_bridge.sources.base import SyncPage

TABLE = "/api/now/table/incident"
_FIELDS = ",".join(SNOW_INCIDENT_FIELDS)
_NUMBER = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class ServiceNowAuthError(RuntimeError):
    """ServiceNow rejected the credentials (HTTP 401/403). Not retried, not a breaker failure."""


class ServiceNowSource:
    name = "servicenow"

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        page_size: int = 50,
        timeout_seconds: float = 3.0,
        retry_base_delay: float = 0.2,
        client: httpx.AsyncClient | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self._auth = (username, password)
        self._page_size = page_size
        self._retry_base_delay = retry_base_delay
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url, auth=self._auth, timeout=timeout_seconds
        )
        self._breaker = breaker or CircuitBreaker("servicenow")

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def breaker_snapshot(self) -> dict:
        return self._breaker.snapshot()

    async def _request(self, method: str, **kwargs: Any) -> list[dict[str, str]] | dict[str, str]:
        """One logical call: retried on transient errors, all inside a single breaker call."""

        async def once() -> Any:
            try:
                response = await self._client.request(method, TABLE, auth=self._auth, **kwargs)
            except httpx.TimeoutException as exc:
                raise TransientUpstreamError(f"ServiceNow timed out: {exc!r}") from exc
            except httpx.TransportError as exc:
                raise TransientUpstreamError(f"ServiceNow unreachable: {exc!r}") from exc
            status = response.status_code
            if status == 429 or status >= 500:
                raise TransientUpstreamError(f"ServiceNow returned HTTP {status}")
            if status in (401, 403):
                raise ServiceNowAuthError(f"ServiceNow rejected the credentials (HTTP {status})")
            response.raise_for_status()
            return response.json()["result"]

        return await self._breaker.call(
            lambda: retry_with_backoff(once, base_delay=self._retry_base_delay)
        )

    async def _fetch(self, query: str) -> list[Incident]:
        rows = await self._request(
            "GET",
            params={
                "sysparm_query": query,
                "sysparm_fields": _FIELDS,
                "sysparm_display_value": "false",
                "sysparm_exclude_reference_link": "true",
                "sysparm_limit": self._page_size,
            },
        )
        return [Incident.from_servicenow(row) for row in rows]

    async def list_changed_since(self, cursor: datetime) -> SyncPage:
        """Keyset-paged pull ordered by (sys_updated_on, sys_id); no offsets.

        Offsets shift when a row changes between requests and can lose rows, so each page
        resumes from the last row seen: first the rest of its timestamp group, then later
        timestamps. A row updated mid-sync may be seen twice; the newest copy wins.
        """
        order = "^ORDERBYsys_updated_on^ORDERBYsys_id"
        by_id: dict[str, Incident] = {}

        def collect(page: list[Incident]) -> None:
            for incident in page:
                seen = by_id.get(incident.sys_id)
                if seen is None or incident.updated_at >= seen.updated_at:
                    by_id[incident.sys_id] = incident

        page = await self._fetch(f"sys_updated_on>={format_snow_datetime(cursor)}{order}")
        collect(page)
        while len(page) == self._page_size:
            last_stamp = page[-1].updated_at
            stamp = format_snow_datetime(last_stamp)
            last_id = page[-1].sys_id
            # Drain the remainder of the last row's timestamp group.
            while len(page) == self._page_size:
                page = await self._fetch(
                    f"sys_updated_on={stamp}^sys_id>{last_id}^ORDERBYsys_id"
                )
                collect(page)
                if page:
                    if page[-1].sys_id <= last_id:
                        raise TransientUpstreamError(
                            "ServiceNow made no progress paging by sys_id "
                            f"(page ended at {page[-1].sys_id!r}, not after {last_id!r})"
                        )
                    last_id = page[-1].sys_id
            page = await self._fetch(f"sys_updated_on>{stamp}{order}")
            collect(page)
            if page and page[-1].updated_at <= last_stamp:
                raise TransientUpstreamError(
                    "ServiceNow made no progress paging by timestamp "
                    f"(page ended at {format_snow_datetime(page[-1].updated_at)}, not after {stamp})"
                )
        incidents = list(by_id.values())
        next_cursor = max((i.updated_at for i in incidents), default=None)
        return SyncPage(incidents=incidents, next_cursor=next_cursor)

    async def get(self, number: str) -> Incident | None:
        # The number is interpolated into an encoded query; reject anything that could add terms.
        if not isinstance(number, str) or not _NUMBER.fullmatch(number):
            raise ValueError(f"Invalid incident number: {number!r}")
        rows = await self._request(
            "GET",
            params={
                "sysparm_query": f"number={number}",
                "sysparm_fields": _FIELDS,
                "sysparm_display_value": "false",
                "sysparm_exclude_reference_link": "true",
                "sysparm_limit": 1,
            },
        )
        return Incident.from_servicenow(rows[0]) if rows else None

    async def create(self, fields: dict[str, str]) -> Incident:
        record = await self._request("POST", json=fields)
        # POST returns reference fields as bare sys_ids; re-read by number for the dot-walked names.
        created = await self.get(record["number"])
        if created is None:
            raise RuntimeError(f"Created incident {record['number']} could not be read back")
        return created
