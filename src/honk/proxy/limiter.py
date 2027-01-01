"""Admission control for the rate-limit proxy (#24).

Four limits, all with a safety margin:

* **rpm**: requests in any 60 s (each upstream attempt counts);
* **tpm**: input+output tokens in any 60 s;
* **daily_credits**: credits in any 24 h, where
  ``credits = input * input_weight + output * output_weight`` (weights may be 0);
* **concurrency**: requests in flight.

Before a request goes upstream, :meth:`Limiter.admit` *reserves* an estimate. When the
response is done, :meth:`Ticket.finish` replaces it with the actual usage.

Per-minute limits and concurrency **wait** (up to ``max_wait``) for room; the daily
budget **fails fast** with :class:`DailyLimitError`, since waiting hours is useless.

The gateway's own ``X-RateLimit-*`` headers win over the configuration: a reported
``Limit`` replaces the configured one (logged when they differ), and a reported
``Remaining`` of 0 blocks that dimension until its ``Reset``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from honk.proxy.ledger import DAY_SECONDS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from honk.proxy.ledger import CreditLedger

log = logging.getLogger(__name__)

MINUTE = 60.0
DIMENSIONS = ("rpm", "tpm", "daily_credits", "concurrency")
# Gateway header dimension (lower-cased) -> our name. Unknown dimensions are kept
# under their own name so new ones show up in /__honk/usage without code changes.
HEADER_ALIASES = {
    "credits-day": "daily_credits",
    "concurrent": "concurrency",
    "tokens-minute": "tpm",
    "tokens": "tpm",
    "requests-minute": "rpm",
    "requests": "rpm",
}
_HEADER = re.compile(r"^x-ratelimit-(limit|remaining|reset)-(.+)$", re.IGNORECASE)


@dataclass(slots=True)
class _Entry:
    t: float
    amount: int


class SlidingWindow:
    """Sum of amounts added in the last ``span`` seconds."""

    def __init__(self, span: float) -> None:
        self.span = span
        self._entries: deque[_Entry] = deque()

    def _prune(self, now: float) -> None:
        while self._entries and self._entries[0].t <= now - self.span:
            self._entries.popleft()

    def total(self, now: float) -> int:
        self._prune(now)
        return sum(e.amount for e in self._entries)

    def add(self, now: float, amount: int) -> _Entry:
        entry = _Entry(now, amount)
        self._entries.append(entry)
        return entry

    def wait_for(self, now: float, needed: int, limit: int) -> float:
        """Seconds until ``needed`` more fits under ``limit`` (0 if it fits now).

        A request larger than the whole limit is let through once the window is empty,
        so it can't wait forever.
        """
        running = self.total(now)
        if running + needed <= limit:
            return 0.0
        for entry in self._entries:
            running -= entry.amount
            if running + needed <= limit:
                return max(0.0, entry.t + self.span - now)
        return max(0.0, self._entries[-1].t + self.span - now) if self._entries else 0.0


@dataclass(slots=True)
class GatewayReading:
    """What the gateway last said about one dimension."""

    limit: int | None = None
    remaining: int | None = None
    reset_at: float | None = None
    observed_at: float = 0.0
    used_at_observation: int = 0
    """Our own window total when ``remaining`` was read, to discount later usage."""


def parse_ratelimit_headers(
    headers: Iterable[tuple[str, str]],
) -> dict[str, dict[str, float]]:
    """``X-RateLimit-{Limit,Remaining,Reset}-<Dim>`` → ``{dim: {kind: value}}``."""
    out: dict[str, dict[str, float]] = {}
    for name, value in headers:
        if not (m := _HEADER.match(name.strip())):
            continue
        try:
            number = float(value.strip())
        except ValueError:
            continue
        dim = HEADER_ALIASES.get(m.group(2).lower(), m.group(2).lower())
        out.setdefault(dim, {})[m.group(1).lower()] = number
    return out


def fmt_wait(seconds: float) -> str:
    """``3h 20m`` / ``45m``, rounded up to a whole minute."""
    hours, minutes = divmod(math.ceil(seconds / 60), 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


class LimitError(Exception):
    def __init__(self, dimension: str, retry_after: float, message: str) -> None:
        super().__init__(message)
        self.dimension = dimension
        self.retry_after = max(1, math.ceil(retry_after))


class DailyLimitError(LimitError):
    """The rolling-24h credit budget can't fit the request; fail fast."""


class BurstTimeoutError(LimitError):
    """A per-minute limit or concurrency didn't free up within ``max_wait``."""


@dataclass
class Ticket:
    """One admitted request. Call :meth:`finish` or :meth:`cancel` exactly once."""

    limiter: Limiter
    tokens: _Entry
    credits: _Entry | None
    requests: list[_Entry] = field(default_factory=list[_Entry])
    released: bool = False

    def add_attempt(self) -> None:
        """Another upstream attempt (e.g. retrying a burst 429) counts as a request."""
        self.requests.append(self.limiter.rpm_window.add(self.limiter.clock(), 1))

    def finish(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        credits: int,
        model: str | None,
        path: str | None,
    ) -> None:
        self.tokens.amount = input_tokens + output_tokens
        if self.credits is not None:
            self.credits.amount = credits
        elif credits:
            self.credits = self.limiter.credit_window.add(self.limiter.clock(), credits)
        self.limiter.record(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            credits=credits,
            model=model,
            path=path,
        )
        self._release()

    def cancel(self, *, refund: bool) -> None:
        """Give the slot back; ``refund`` also returns the reservation (nothing was sent)."""
        if refund:
            self.tokens.amount = 0
            if self.credits is not None:
                self.credits.amount = 0
            for req in self.requests:
                req.amount = 0
        self._release()

    def _release(self) -> None:
        if not self.released:
            self.released = True
            self.limiter.release_slot()


class Limiter:
    def __init__(
        self,
        limits: Mapping[str, int],
        *,
        safety_margin: float = 0.0,
        max_wait: float = 60.0,
        ledger: CreditLedger | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.configured = dict(limits)
        self.safety_margin = safety_margin
        self.max_wait = max_wait
        self.ledger = ledger
        self.clock = clock
        self.sleep = sleep
        self.rpm_window = SlidingWindow(MINUTE)
        self.tpm_window = SlidingWindow(MINUTE)
        self.credit_window = SlidingWindow(DAY_SECONDS)
        self.gateway: dict[str, GatewayReading] = {}
        self.in_flight = 0
        self._slots = asyncio.Condition()
        self.credit_blocked_until = 0.0
        self.credit_reset_known = False
        """Whether the gateway gave that time, rather than it being our guess (#52)."""
        if ledger is not None:
            for ts, credits in ledger.window(clock()):
                self.credit_window.add(ts, credits)

    # ----------------------------------------------------------------- limits
    def limit(self, dim: str) -> int | None:
        """Effective limit: the gateway's if it reported one, else the configured one."""
        reading = self.gateway.get(dim)
        if reading is not None and reading.limit is not None:
            return reading.limit
        return self.configured.get(dim)

    def budget(self, dim: str) -> int | None:
        """The limit with the safety margin applied."""
        limit = self.limit(dim)
        if limit is None:
            return None
        return max(1, math.floor(limit * (1 - self.safety_margin)))

    def _window(self, dim: str) -> SlidingWindow:
        return {"rpm": self.rpm_window, "tpm": self.tpm_window}.get(dim, self.credit_window)

    def _gateway_wait(self, dim: str, now: float, needed: int) -> float:
        """Seconds to wait because the gateway itself said this dimension is used up."""
        reading = self.gateway.get(dim)
        if reading is None or reading.remaining is None or reading.reset_at is None:
            return 0.0
        if reading.reset_at <= now:
            return 0.0
        spent_since = max(0, self._window(dim).total(now) - reading.used_at_observation)
        if reading.remaining - spent_since >= needed:
            return 0.0
        return reading.reset_at - now

    # --------------------------------------------------------------- admission
    async def admit(self, *, tokens: int, credits: int) -> Ticket:
        """Reserve capacity for one request, waiting for per-minute room if needed."""
        start = self.clock()
        deadline = start + self.max_wait
        while True:
            now = self.clock()
            self._check_daily(now, credits)
            waits = {
                "rpm": self._minute_wait("rpm", now, 1),
                "tpm": self._minute_wait("tpm", now, tokens),
            }
            dim, wait = max(waits.items(), key=lambda kv: kv[1])
            if wait <= 0:
                break
            if now + wait > deadline:
                raise BurstTimeoutError(
                    dim, wait, f"{dim} limit reached; retry in {math.ceil(wait)}s"
                )
            await self.sleep(wait)
        await self._acquire_slot(deadline - self.clock())
        now = self.clock()
        return Ticket(
            limiter=self,
            tokens=self.tpm_window.add(now, tokens),
            credits=self.credit_window.add(now, credits) if credits else None,
            requests=[self.rpm_window.add(now, 1)],
        )

    def _minute_wait(self, dim: str, now: float, needed: int) -> float:
        wait = self._gateway_wait(dim, now, needed)
        budget = self.budget(dim)
        if budget is not None:
            wait = max(wait, self._window(dim).wait_for(now, needed, budget))
        return wait

    def _check_daily(self, now: float, credits: int) -> None:
        if credits <= 0:
            return  # zero-weight models don't draw on the daily budget
        if self.credit_blocked_until > now:
            wait = self.credit_blocked_until - now
            resets = f"; resets in {fmt_wait(wait)}" if self.credit_reset_known else ""
            raise DailyLimitError(
                "daily_credits", wait, f"the 24-hour credit allowance is used up{resets}"
            )
        wait = self._gateway_wait("daily_credits", now, credits)
        budget = self.budget("daily_credits")
        if budget is not None:
            wait = max(wait, self.credit_window.wait_for(now, credits, budget))
        if wait > 0:
            raise DailyLimitError(
                "daily_credits",
                wait,
                f"this request (~{credits} credits) would exceed the 24-hour credit allowance; "
                f"retry in {fmt_wait(wait)}",
            )

    async def _acquire_slot(self, timeout: float) -> None:
        budget = self.budget("concurrency")
        if budget is None:
            self.in_flight += 1
            return
        async with self._slots:
            try:
                await asyncio.wait_for(
                    self._slots.wait_for(
                        lambda: self.in_flight < (self.budget("concurrency") or budget)
                    ),
                    timeout=max(0.0, timeout),
                )
            except TimeoutError:
                raise BurstTimeoutError(
                    "concurrency", 1, "too many requests in flight; retry shortly"
                ) from None
            self.in_flight += 1

    def _slot_free(self) -> bool:
        budget = self.budget("concurrency")
        return budget is None or self.in_flight < budget

    def release_slot(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)

        async def _notify() -> None:
            async with self._slots:
                self._slots.notify(1)

        # No running loop (synchronous callers in tests): nothing can be waiting.
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(_notify())

    # ---------------------------------------------------------------- feedback
    def record(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        credits: int,
        model: str | None,
        path: str | None,
    ) -> None:
        if self.ledger is not None:
            self.ledger.record(
                self.clock(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                credits=credits,
                model=model,
                path=path,
            )

    def observe(self, headers: Iterable[tuple[str, str]]) -> None:
        """Take the gateway's ``X-RateLimit-*`` headers as the authoritative state."""
        now = self.clock()
        for dim, values in parse_ratelimit_headers(headers).items():
            reading = self.gateway.setdefault(dim, GatewayReading())
            if "limit" in values:
                limit = int(values["limit"])
                configured = self.configured.get(dim)
                if configured is not None and limit not in (configured, reading.limit):
                    log.warning(
                        "gateway reports %s limit %d, configured %d; using the gateway's",
                        dim,
                        limit,
                        configured,
                    )
                reading.limit = limit
            if "remaining" in values:
                reading.remaining = int(values["remaining"])
                reading.observed_at = now
                if dim in ("rpm", "tpm", "daily_credits"):
                    reading.used_at_observation = self._window(dim).total(now)
            if "reset" in values:
                reading.reset_at = now + values["reset"]

    def block_credits(self, retry_after: float | None) -> None:
        """The gateway said the daily credits are exhausted: fail fast until reset.

        If it didn't say when that is, try it again in an hour.
        """
        until = self.clock() + (3600 if retry_after is None else retry_after)
        if until > self.credit_blocked_until:
            self.credit_blocked_until = until
            self.credit_reset_known = retry_after is not None

    # ---------------------------------------------------------------- reporting
    def snapshot(self) -> dict[str, object]:
        now = self.clock()
        used = {
            "rpm": self.rpm_window.total(now),
            "tpm": self.tpm_window.total(now),
            "daily_credits": self.credit_window.total(now),
            "concurrency": self.in_flight,
        }
        return {
            "limits": {dim: self.limit(dim) for dim in DIMENSIONS},
            "used": used,
            "gateway": {
                dim: {
                    "limit": r.limit,
                    "remaining": r.remaining,
                    "reset_in": max(0.0, r.reset_at - now) if r.reset_at is not None else None,
                }
                for dim, r in self.gateway.items()
            },
            "credits_blocked_for": max(0.0, self.credit_blocked_until - now),
        }
