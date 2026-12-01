"""Proxy admission control (#24), on a fake clock: no real waiting."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from honk.config import ProxyConfig, ProxyLimitsConfig
from honk.proxy.ledger import DAY_SECONDS, CreditLedger
from honk.proxy.limiter import (
    BurstTimeoutError,
    DailyLimitError,
    Limiter,
    SlidingWindow,
    parse_ratelimit_headers,
)

if TYPE_CHECKING:
    from pathlib import Path


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def limiter(clock: FakeClock, **limits: int) -> Limiter:
    base = {"rpm": 1000, "tpm": 10**9, "daily_credits": 10**12, "concurrency": 100}
    base.update(limits)
    return Limiter(base, max_wait=120, clock=clock, sleep=clock.sleep)


async def done(lim: Limiter, tokens: int = 0, credits: int = 0) -> None:
    ticket = await lim.admit(tokens=tokens, credits=credits)
    ticket.finish(input_tokens=tokens, output_tokens=0, credits=credits, model="m", path="/p")


# ---------------------------------------------------------------- sliding window
def test_sliding_window_totals_and_waits() -> None:
    w = SlidingWindow(60)
    w.add(0, 5)
    w.add(30, 5)
    assert w.wait_for(31, 0, 10) == 0
    assert w.wait_for(31, 1, 10) == 29  # room once the t=0 entry expires
    assert w.wait_for(31, 6, 10) == 59  # 5 + 6 > 10 until both entries expire
    assert w.wait_for(31, 11, 10) == 59  # bigger than the limit: when the window is empty
    assert w.total(59) == 10
    assert w.total(60) == 5  # the first entry expired at exactly t=60 (time only moves on)


# ------------------------------------------------------------------ per-minute
async def test_rpm_waits_for_the_window() -> None:
    clock = FakeClock()
    lim = limiter(clock, rpm=2)
    await done(lim)
    clock.now += 10
    await done(lim)
    clock.now += 10
    await done(lim)  # third request in the minute: waits until the first expires
    assert clock.slept == [40]


async def test_tpm_waits_and_reconciles_to_actual_usage() -> None:
    clock = FakeClock()
    lim = limiter(clock, tpm=1000)
    ticket = await lim.admit(tokens=900, credits=0)  # estimate
    ticket.finish(input_tokens=100, output_tokens=50, credits=0, model="m", path="/p")
    assert lim.tpm_window.total(clock.now) == 150  # reconciled, not the estimate
    await done(lim, tokens=800)
    assert clock.slept == []
    await done(lim, tokens=200)  # 150+800+200 > 1000: wait for the first to expire
    assert clock.slept == [60]


async def test_burst_gives_up_after_max_wait() -> None:
    clock = FakeClock()
    lim = limiter(clock, rpm=1)
    lim.max_wait = 30
    await done(lim)
    with pytest.raises(BurstTimeoutError) as info:
        await lim.admit(tokens=0, credits=0)
    assert info.value.dimension == "rpm"
    assert info.value.retry_after == 60


async def test_safety_margin() -> None:
    clock = FakeClock()
    lim = limiter(clock, rpm=10)
    lim.safety_margin = 0.2
    assert lim.budget("rpm") == 8
    for _ in range(8):
        await done(lim)
    assert clock.slept == []
    await done(lim)
    assert clock.slept == [60]


# ---------------------------------------------------------------- daily credits
async def test_daily_credits_fail_fast_with_retry_after() -> None:
    clock = FakeClock()
    lim = limiter(clock, daily_credits=1000)
    await done(lim, credits=600)
    clock.now += 3600
    await done(lim, credits=300)
    with pytest.raises(DailyLimitError) as info:
        await lim.admit(tokens=0, credits=200)
    # Room again once the first 600 credits leave the rolling 24h window.
    assert info.value.retry_after == DAY_SECONDS - 3600
    assert clock.slept == []  # never waits for the daily limit


async def test_zero_weight_models_skip_the_daily_budget_but_not_rpm() -> None:
    clock = FakeClock()
    lim = limiter(clock, daily_credits=10, rpm=1)
    await done(lim, credits=10)
    lim.block_credits(3600)
    await done(lim, tokens=5, credits=0)  # free model: daily budget doesn't apply...
    assert clock.slept == [60]  # ...but RPM still does


async def test_gateway_credit_429_blocks_until_reset() -> None:
    clock = FakeClock()
    lim = limiter(clock)
    lim.block_credits(3600)
    with pytest.raises(DailyLimitError) as info:
        await lim.admit(tokens=1, credits=1)
    assert info.value.retry_after == 3600
    clock.now += 3601
    await done(lim, credits=1)


async def test_ledger_survives_restart(tmp_path: Path) -> None:
    clock = FakeClock()
    ledger = CreditLedger(tmp_path / "ledger.sqlite")
    lim = Limiter({"daily_credits": 1000}, ledger=ledger, clock=clock, sleep=clock.sleep)
    await done(lim, tokens=10, credits=700)
    ledger.close()

    clock.now += 60
    reopened = CreditLedger(tmp_path / "ledger.sqlite")
    again = Limiter({"daily_credits": 1000}, ledger=reopened, clock=clock, sleep=clock.sleep)
    assert again.credit_window.total(clock.now) == 700
    with pytest.raises(DailyLimitError):
        await again.admit(tokens=0, credits=400)
    reopened.close()

    clock.now += DAY_SECONDS
    later = CreditLedger(tmp_path / "ledger.sqlite")
    assert later.window(clock.now) == []  # pruned after 24h
    later.close()


# ------------------------------------------------------------------ concurrency
async def test_concurrency_waits_for_a_free_slot() -> None:
    lim = Limiter({"concurrency": 1}, max_wait=5)
    first = await lim.admit(tokens=0, credits=0)
    waiter = asyncio.create_task(lim.admit(tokens=0, credits=0))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    first.cancel(refund=False)
    second = await asyncio.wait_for(waiter, 2)
    assert lim.in_flight == 1
    second.cancel(refund=True)
    second.cancel(refund=True)  # idempotent
    assert lim.in_flight == 0


async def test_concurrency_timeout() -> None:
    lim = Limiter({"concurrency": 1}, max_wait=0.05)
    held = await lim.admit(tokens=0, credits=0)
    with pytest.raises(BurstTimeoutError) as info:
        await lim.admit(tokens=0, credits=0)
    assert info.value.dimension == "concurrency"
    held.cancel(refund=False)


async def test_cancel_with_refund_returns_the_reservation() -> None:
    clock = FakeClock()
    lim = limiter(clock)
    ticket = await lim.admit(tokens=500, credits=50)
    ticket.add_attempt()
    ticket.cancel(refund=True)
    snap = lim.snapshot()
    assert snap["used"] == {"rpm": 0, "tpm": 0, "daily_credits": 0, "concurrency": 0}


async def test_finish_without_reserved_credits_still_counts_them() -> None:
    clock = FakeClock()
    lim = limiter(clock)
    ticket = await lim.admit(tokens=10, credits=0)  # e.g. weights learned only afterwards
    ticket.finish(input_tokens=10, output_tokens=5, credits=30, model="m", path="/p")
    assert lim.credit_window.total(clock.now) == 30


# -------------------------------------------------------------- gateway headers
def test_parse_ratelimit_headers() -> None:
    parsed = parse_ratelimit_headers(
        [
            ("X-RateLimit-Limit-Credits-Day", "2000000"),
            ("x-ratelimit-remaining-credits-day", "0"),
            ("X-RateLimit-Reset-Credits-Day", "3600"),
            ("X-RateLimit-Limit-Concurrent", "20"),
            ("X-RateLimit-Remaining-Tokens-Minute", "1234"),
            ("X-RateLimit-Limit-Widgets", "7"),  # unknown dimension kept as-is
            ("X-RateLimit-Limit-Requests-Minute", "not a number"),
            ("Content-Type", "application/json"),
        ]
    )
    assert parsed == {
        "daily_credits": {"limit": 2_000_000, "remaining": 0, "reset": 3600},
        "concurrency": {"limit": 20},
        "tpm": {"remaining": 1234},
        "widgets": {"limit": 7},
    }


async def test_gateway_limits_override_config(caplog: pytest.LogCaptureFixture) -> None:
    clock = FakeClock()
    lim = limiter(clock, rpm=120)
    lim.observe([("X-RateLimit-Limit-Requests-Minute", "60")])
    assert lim.limit("rpm") == 60
    assert "gateway reports rpm limit 60, configured 120" in caplog.text
    caplog.clear()
    lim.observe([("X-RateLimit-Limit-Requests-Minute", "60")])
    assert caplog.text == ""  # only warned once per change


async def test_gateway_remaining_zero_blocks_until_reset() -> None:
    clock = FakeClock()
    lim = limiter(clock)
    lim.observe(
        [("X-RateLimit-Remaining-Tokens-Minute", "0"), ("X-RateLimit-Reset-Tokens-Minute", "12")]
    )
    await done(lim, tokens=1)
    assert clock.slept == [12]


async def test_gateway_remaining_credits_discount_later_usage() -> None:
    clock = FakeClock()
    lim = limiter(clock)
    lim.observe(
        [
            ("X-RateLimit-Remaining-Credits-Day", "100"),
            ("X-RateLimit-Reset-Credits-Day", "600"),
        ]
    )
    await done(lim, credits=80)
    with pytest.raises(DailyLimitError) as info:
        await lim.admit(tokens=0, credits=30)  # 100 - 80 spent since the reading < 30
    assert info.value.retry_after == 600
    clock.now += 601
    await done(lim, credits=30)  # the reading has expired


def test_snapshot_reports_limits_usage_and_gateway() -> None:
    clock = FakeClock()
    lim = limiter(clock, rpm=5)
    lim.observe([("X-RateLimit-Limit-Credits-Day", "7"), ("X-RateLimit-Reset-Credits-Day", "10")])
    snap = lim.snapshot()
    assert snap["limits"] == {"rpm": 5, "tpm": 10**9, "daily_credits": 7, "concurrency": 100}
    assert snap["gateway"] == {"daily_credits": {"limit": 7, "remaining": None, "reset_in": 10}}


# ----------------------------------------------------------------------- config
def test_limit_presets_and_overrides() -> None:
    assert ProxyLimitsConfig().resolved() == {
        "daily_credits": 5_000_000,
        "tpm": 500_000,
        "rpm": 120,
        "concurrency": 50,
    }
    assert ProxyLimitsConfig(tier="tier0", rpm=30).resolved()["rpm"] == 30
    with pytest.raises(ValueError, match="custom"):
        ProxyLimitsConfig(tier="custom", rpm=1).resolved()
    custom = ProxyLimitsConfig(
        tier="custom", daily_credits=25_000_000, tpm=1, rpm=2, concurrency=100
    ).resolved()
    assert custom["daily_credits"] == 25_000_000


@pytest.mark.parametrize("listen", ["0.0.0.0:8787", "192.168.1.2:80", "127.0.0.1", "127.0.0.1:x"])
def test_proxy_listens_on_loopback_only(listen: str) -> None:
    with pytest.raises(ValueError, match="loopback"):
        ProxyConfig(listen=listen)


def test_proxy_base_url() -> None:
    assert ProxyConfig().base_url == "http://127.0.0.1:8787"
    assert ProxyConfig(listen="[::1]:9000").base_url == "http://[::1]:9000"
    assert ProxyConfig(multipliers={"m": [1, 2]}).multipliers == {"m": (1, 2)}  # type: ignore[dict-item]
