import asyncio

import httpx
import pytest

from digital_bridge.resilience import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    TransientUpstreamError,
    retry_with_backoff,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _fail() -> None:
    raise TransientUpstreamError("boom")


async def _ok() -> str:
    return "ok"


async def _trip(breaker: CircuitBreaker) -> None:
    for _ in range(breaker.failure_threshold):
        with pytest.raises(TransientUpstreamError):
            await breaker.call(_fail)


async def test_opens_after_three_failures():
    breaker = CircuitBreaker("snow")
    for _ in range(2):
        with pytest.raises(TransientUpstreamError):
            await breaker.call(_fail)
    assert breaker.state == "CLOSED"
    with pytest.raises(TransientUpstreamError):
        await breaker.call(_fail)
    assert breaker.state == "OPEN"

    called = False

    async def fn() -> str:
        nonlocal called
        called = True
        return "x"

    with pytest.raises(CircuitBreakerOpenError) as exc:
        await breaker.call(fn)
    assert not called
    assert exc.value.retry_after_seconds >= 0
    snap = breaker.snapshot()
    assert snap["name"] == "snow"
    assert snap["state"] == "OPEN"
    assert snap["consecutive_failures"] == 3


async def test_half_open_after_reset_timeout_then_closes_on_success():
    clock = FakeClock()
    breaker = CircuitBreaker("snow", reset_timeout_seconds=15.0, clock=clock)
    await _trip(breaker)
    clock.now += 10
    assert breaker.state == "OPEN"
    assert breaker.snapshot()["retry_after_seconds"] == pytest.approx(5.0)
    clock.now += 5
    assert breaker.state == "HALF_OPEN"
    assert await breaker.call(_ok) == "ok"
    assert breaker.state == "CLOSED"
    assert breaker.snapshot()["consecutive_failures"] == 0


async def test_half_open_failure_reopens():
    clock = FakeClock()
    breaker = CircuitBreaker("snow", reset_timeout_seconds=15.0, clock=clock)
    await _trip(breaker)
    clock.now += 15
    assert breaker.state == "HALF_OPEN"
    with pytest.raises(TransientUpstreamError):
        await breaker.call(_fail)
    assert breaker.state == "OPEN"
    # fresh reset timer
    clock.now += 14
    assert breaker.state == "OPEN"
    clock.now += 1
    assert breaker.state == "HALF_OPEN"


async def test_non_transient_errors_do_not_count():
    breaker = CircuitBreaker("snow")

    async def bad() -> None:
        raise ValueError("nope")

    for _ in range(5):
        with pytest.raises(ValueError):
            await breaker.call(bad)
    assert breaker.state == "CLOSED"
    assert breaker.snapshot()["consecutive_failures"] == 0


async def test_httpx_errors_count():
    breaker = CircuitBreaker("snow", failure_threshold=2)

    async def timeout() -> None:
        raise httpx.ReadTimeout("slow")

    async def transport() -> None:
        raise httpx.ConnectError("down")

    with pytest.raises(httpx.ReadTimeout):
        await breaker.call(timeout)
    with pytest.raises(httpx.ConnectError):
        await breaker.call(transport)
    assert breaker.state == "OPEN"


async def test_retry_succeeds_on_third_attempt(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TransientUpstreamError("again")
        return "done"

    assert await retry_with_backoff(flaky) == "done"
    assert calls == 3
    assert len(sleeps) == 2
    assert 0 <= sleeps[0] <= 0.2
    assert 0 <= sleeps[1] <= 0.4


async def test_retry_gives_up_and_reraises(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls = 0

    async def always() -> None:
        nonlocal calls
        calls += 1
        raise TransientUpstreamError("still down")

    with pytest.raises(TransientUpstreamError):
        await retry_with_backoff(always, attempts=3)
    assert calls == 3
    assert len(sleeps) == 2  # no sleep after the last attempt


async def test_retry_does_not_retry_other_exceptions(monkeypatch):
    async def fake_sleep(delay: float) -> None:
        raise AssertionError("must not sleep")

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls = 0

    async def bad() -> None:
        nonlocal calls
        calls += 1
        raise ValueError("x")

    with pytest.raises(ValueError):
        await retry_with_backoff(bad)
    assert calls == 1


# --- ownership of the trial slot / stale calls (fix round 1) ---


class Gated:
    """Fake upstream call that blocks until released, then raises or returns."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.exc = exc

    async def __call__(self) -> str:
        self.started.set()
        await self.release.wait()
        if self.exc is not None:
            raise self.exc
        return "late"


async def _half_open(clock: FakeClock) -> CircuitBreaker:
    breaker = CircuitBreaker("snow", reset_timeout_seconds=15.0, clock=clock)
    await _trip(breaker)
    clock.now += 15
    assert breaker.state == "HALF_OPEN"
    return breaker


async def test_stale_non_counted_error_does_not_free_trial_slot():
    clock = FakeClock()
    breaker = CircuitBreaker("snow", failure_threshold=2, reset_timeout_seconds=15.0, clock=clock)
    stale = Gated(ValueError("late"))
    stale_task = asyncio.create_task(breaker.call(stale))
    await stale.started.wait()  # started while CLOSED
    await _trip(breaker)
    clock.now += 15
    trial = Gated()
    trial_task = asyncio.create_task(breaker.call(trial))
    await trial.started.wait()  # the real HALF_OPEN trial

    stale.release.set()
    with pytest.raises(ValueError):
        await stale_task
    with pytest.raises(CircuitBreakerOpenError):
        await breaker.call(_ok)  # slot still taken

    trial.release.set()
    assert await trial_task == "late"
    assert breaker.state == "CLOSED"


async def test_stale_success_does_not_close_open_breaker():
    breaker = CircuitBreaker("snow")
    stale = Gated()
    stale_task = asyncio.create_task(breaker.call(stale))
    await stale.started.wait()
    await _trip(breaker)
    assert breaker.state == "OPEN"
    stale.release.set()
    assert await stale_task == "late"
    assert breaker.state == "OPEN"
    assert breaker.snapshot()["consecutive_failures"] == 3


async def test_stale_counted_failure_does_not_extend_open_window():
    clock = FakeClock()
    breaker = CircuitBreaker("snow", reset_timeout_seconds=15.0, clock=clock)
    stale = Gated(TransientUpstreamError("late"))
    stale_task = asyncio.create_task(breaker.call(stale))
    await stale.started.wait()
    await _trip(breaker)
    clock.now += 5
    stale.release.set()
    with pytest.raises(TransientUpstreamError):
        await stale_task
    assert breaker.snapshot()["retry_after_seconds"] == pytest.approx(10.0)


async def test_non_counted_error_keeps_failure_count():
    breaker = CircuitBreaker("snow")
    for _ in range(2):
        with pytest.raises(TransientUpstreamError):
            await breaker.call(_fail)

    async def bad() -> None:
        raise ValueError("x")

    with pytest.raises(ValueError):
        await breaker.call(bad)
    assert breaker.snapshot()["consecutive_failures"] == 2
    assert breaker.state == "CLOSED"


async def test_non_counted_error_in_trial_stays_half_open_and_readmits():
    clock = FakeClock()
    breaker = await _half_open(clock)

    async def bad() -> None:
        raise ValueError("x")

    with pytest.raises(ValueError):
        await breaker.call(bad)
    assert breaker.state == "HALF_OPEN"
    trial = Gated()
    task = asyncio.create_task(breaker.call(trial))
    await trial.started.wait()  # admitted as the new trial
    with pytest.raises(CircuitBreakerOpenError):
        await breaker.call(_ok)
    trial.release.set()
    await task
    assert breaker.state == "CLOSED"
