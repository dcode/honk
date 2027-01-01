"""Reading the proxy's ``/__honk/usage`` from honk and ``honk proxy status`` (#24).

Talks plain HTTP/1.1 to the loopback listener directly, so system proxy settings
(``HTTPS_PROXY`` etc.) never get in the way.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any, cast
from urllib.parse import urlsplit

from honk.proxy import http
from honk.proxy.limiter import fmt_wait
from honk.proxy.server import USAGE_PATH

type Snapshot = dict[str, Any]

DIMENSION_LABELS = {
    "daily_credits": "credits/24h",
    "tpm": "tokens/min",
    "rpm": "requests/min",
    "concurrency": "in flight",
}


async def fetch_usage(base_url: str, timeout: float = 2.0) -> Snapshot | None:
    """The proxy's usage snapshot, or None if it isn't reachable or answers oddly."""
    url = urlsplit(base_url)
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(url.hostname, url.port)
            await http.send_request(
                writer, "GET", USAGE_PATH, [("Host", url.netloc), ("Connection", "close")], b""
            )
            head = await http.read_response_head(reader)
            body = b"".join([c async for c in http.iter_body(reader, head, "GET")])
        if head.status != 200:
            return None
        data = json.loads(body)
    except (OSError, TimeoutError, ValueError, http.HttpError):
        return None
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
    return cast("Snapshot", data) if isinstance(data, dict) else None


def fmt_count(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    return f"{n:g}"


def rows(snapshot: Snapshot) -> list[tuple[str, int, int | None]]:
    """``(label, used, limit)`` for each limit dimension."""
    used: dict[str, int] = snapshot.get("used") or {}
    limits: dict[str, int | None] = snapshot.get("limits") or {}
    return [
        (label, int(used.get(dim) or 0), limits.get(dim)) for dim, label in DIMENSION_LABELS.items()
    ]


def status_line(snapshot: Snapshot | None) -> str:
    """Compact status-bar text: the 24h credit use, plus anything near its limit."""
    if snapshot is None:
        return "proxy: down"
    parts: list[str] = []
    blocked = float(snapshot.get("credits_blocked_for") or 0)
    for label, used, limit in rows(snapshot):
        if not limit:
            continue
        share = used / limit
        if label == "credits/24h":
            parts.append(f"credits {fmt_count(used)}/{fmt_count(limit)} ({share:.0%})")
        elif share >= 0.8:
            parts.append(f"{label} {share:.0%}")
    if blocked:
        parts.append(f"⛔ credits out for {fmt_wait(blocked)}")
    return "proxy: " + (" · ".join(parts) or "ok")


def model_notes(snapshot: Snapshot | None) -> dict[str, str]:
    """Per-model credit weights and tool support for the model picker."""
    notes: dict[str, str] = {}
    models: dict[str, dict[str, Any]] = (snapshot or {}).get("models") or {}
    for model_id, info in models.items():
        weights: list[int] = info.get("weights") or [0, 0]
        cost = "free" if not any(weights) else f"credits {weights[0]}x in / {weights[1]}x out"
        tools = info.get("tools")
        notes[model_id] = cost + (" · no tools" if tools is False else "")
    return notes
