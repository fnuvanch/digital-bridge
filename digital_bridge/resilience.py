"""Circuit breaker and jittered retry for upstream (ServiceNow) calls."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Awaitable, Callable, Literal, TypeVar

import httpx

T = TypeVar("T")

State = Literal["CLOSED", "OPEN", "HALF_OPEN"]


class TransientUpstreamError(RuntimeError):
    """A retryable upstream failure (e.g. HTTP 429/5xx)."""


class CircuitBreakerOpenError(RuntimeError):
    """Raised without calling upstream while the breaker is open."""

    def __init__(self, name: str, retry_after_seconds: float) -> None:
        self.name = name
        self.retry_after_seconds = max(0.0, retry_after_seconds)
        super().__init__(
            f"Circuit breaker '{name}' is open; retry after {self.retry_after_seconds:.1f}s"
        )


# Only these exceptions say anything about upstream health.
_COUNTED = (TransientUpstreamError, httpx.TimeoutException, httpx.TransportError)


class CircuitBreaker:
    """Opens after consecutive counted failures; allows one trial call after a reset timeout."""

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        reset_timeout_seconds: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout_seconds = reset_timeout_seconds
        self._clock = clock
        self._state: State = "CLOSED"
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False
        # Bumped on every state transition so a call that started before a transition
        # (e.g. a slow CLOSED-era call) cannot overwrite the newer state when it finishes.
        self._generation = 0

    def _retry_after(self) -> float:
        return max(0.0, self.reset_timeout_seconds - (self._clock() - self._opened_at))

    @property
    def state(self) -> State:
        if self._state == "OPEN" and self._retry_after() <= 0.0:
            self._state = "HALF_OPEN"
            self._generation += 1
            self._trial_in_flight = False
        return self._state

    def snapshot(self) -> dict[str, Any]:
        state = self.state
        return {
            "name": self.name,
            "state": state,
            "consecutive_failures": self._failures,
            "retry_after_seconds": round(self._retry_after(), 2) if state == "OPEN" else 0.0,
        }

    def _open(self) -> None:
        self._state = "OPEN"
        self._opened_at = self._clock()
        self._generation += 1

    async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
        state = self.state
        if state == "OPEN":
            raise CircuitBreakerOpenError(self.name, self._retry_after())
        is_trial = state == "HALF_OPEN"
        if is_trial:
            if self._trial_in_flight:
                raise CircuitBreakerOpenError(self.name, 0.0)
            self._trial_in_flight = True
        generation = self._generation

        try:
            result = await fn()
        except _COUNTED:
            if is_trial:
                self._trial_in_flight = False
            if generation == self._generation:
                self._failures += 1
                if is_trial or self._failures >= self.failure_threshold:
                    self._open()
            raise
        except BaseException:
            # Not an upstream-health signal (includes cancellation): only the trial
            # call frees the trial slot; state and failure count are untouched.
            if is_trial:
                self._trial_in_flight = False
            raise

        if is_trial:
            self._trial_in_flight = False
        if generation == self._generation:
            self._failures = 0
            if self._state != "CLOSED":
                self._state = "CLOSED"
                self._generation += 1
        return result


async def retry_with_backoff(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay: float = 0.2,
    max_delay: float = 2.0,
    retry_on: tuple[type[BaseException], ...] = (TransientUpstreamError,),
) -> T:
    """Call ``fn`` up to ``attempts`` times with full-jitter exponential backoff."""
    for attempt in range(attempts):
        try:
            return await fn()
        except retry_on:
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(random.uniform(0, min(max_delay, base_delay * 2**attempt)))
    raise ValueError("attempts must be >= 1")
