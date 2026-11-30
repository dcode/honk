"""What a request is likely to cost, and what it actually cost (#24).

Handles the four metered API shapes:

==========================  ================================================
``/v1/chat/completions``    ``usage.prompt_tokens`` / ``completion_tokens``
                            (streamed: final chunk if ``include_usage``)
``/v1/embeddings``          ``usage.prompt_tokens``
``/v1/messages``            ``input_tokens`` (``message_start``),
                            ``output_tokens`` (``message_delta``, cumulative)
``/v1/responses``           ``usage`` in the response / ``response.completed``
==========================  ================================================

Streams are parsed incrementally as they pass through; the bytes themselves are
forwarded unchanged.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from typing import Any, cast

CHARS_PER_TOKEN = 4
IMAGE_TOKENS = 1000
"""Rough charge for an inline image (base64 data URL) instead of its byte length."""
MAX_JSON_BUFFER = 20 * 1024 * 1024
_OUTPUT_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


@dataclass(slots=True)
class RequestInfo:
    path: str
    model: str | None
    stream: bool
    input_estimate: int
    output_reserve: int
    body: bytes
    """Body to send upstream (may differ from the client's, e.g. ``include_usage``)."""

    @property
    def token_estimate(self) -> int:
        return self.input_estimate + self.output_reserve


def _text_tokens(value: Any) -> int:
    """Rough token count of the text in a JSON value; inline images count as a flat cost."""
    if isinstance(value, str):
        if value.startswith("data:") and len(value) > 1000:
            return IMAGE_TOKENS
        return len(value) // CHARS_PER_TOKEN + 1
    if isinstance(value, dict):
        return sum(_text_tokens(v) for v in cast("dict[str, Any]", value).values())
    if isinstance(value, list):
        return sum(_text_tokens(v) for v in cast("list[Any]", value))
    return 0


def inspect_request(
    path: str,
    body: bytes,
    *,
    default_output_tokens: int,
    inject_stream_usage: bool,
) -> RequestInfo:
    data: object
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return RequestInfo(
            path, None, False, len(body) // CHARS_PER_TOKEN, default_output_tokens, body
        )
    payload = cast("dict[str, Any]", data)
    model = payload.get("model")
    stream = payload.get("stream") is True
    reserve = next((payload[k] for k in _OUTPUT_KEYS if isinstance(payload.get(k), int)), None)
    if path.endswith("/embeddings"):
        reserve = 0
    elif reserve is None:
        reserve = default_output_tokens
    estimate = _text_tokens({k: v for k, v in payload.items() if k != "model"})

    if (
        inject_stream_usage
        and stream
        and path.endswith("/chat/completions")
        and "stream_options" not in payload
    ):
        payload["stream_options"] = {"include_usage": True}
        body = json.dumps(payload).encode()
    return RequestInfo(
        path, model if isinstance(model, str) else None, stream, estimate, int(reserve), body
    )


@dataclass(slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    exact: bool
    """False when estimated because the response carried no usage."""


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_in(obj: object) -> tuple[int | None, int | None] | None:
    """``(input, output)`` from any of the known usage locations in a JSON object."""
    if not isinstance(obj, dict):
        return None
    data = cast("dict[str, Any]", obj)
    candidates: list[object] = [data.get("usage")]
    for wrapper in ("response", "message"):
        inner = data.get(wrapper)
        if isinstance(inner, dict):
            candidates.append(cast("dict[str, Any]", inner).get("usage"))
    for usage in candidates:
        if isinstance(usage, dict):
            u = cast("dict[str, Any]", usage)
            inp = _int(u.get("prompt_tokens", u.get("input_tokens")))
            out = _int(u.get("completion_tokens", u.get("output_tokens")))
            if inp is not None or out is not None:
                return inp, out
    return None


def _streamed_text(obj: object) -> int:
    """Characters of generated text in one stream event (for the fallback estimate)."""
    if not isinstance(obj, dict):
        return 0
    data = cast("dict[str, Any]", obj)
    total = 0
    choices: list[object] = data.get("choices") or []
    for choice in choices:
        if isinstance(choice, dict):
            delta = cast("dict[str, Any]", choice).get("delta")
            if isinstance(delta, dict):
                content = cast("dict[str, Any]", delta).get("content")
                total += len(content) if isinstance(content, str) else 0
    delta = data.get("delta")
    if isinstance(delta, str):  # /v1/responses output_text.delta
        total += len(delta)
    elif isinstance(delta, dict):  # /v1/messages content_block_delta
        d = cast("dict[str, Any]", delta)
        for key in ("text", "partial_json"):
            if isinstance(d.get(key), str):
                total += len(d[key])
    return total


@dataclass
class UsageTracker:
    """Feed it the response body as it streams; read :meth:`result` at the end."""

    input_estimate: int
    streaming: bool
    input_tokens: int | None = None
    output_tokens: int | None = None
    streamed_chars: int = 0
    _pending: bytes = b""
    _json: bytearray = field(default_factory=bytearray)
    _overflow: bool = False

    def feed(self, chunk: bytes) -> None:
        if self.streaming:
            self._pending += chunk
            *lines, self._pending = self._pending.split(b"\n")
            for line in lines:
                self._sse_line(line)
        elif not self._overflow:
            if len(self._json) + len(chunk) > MAX_JSON_BUFFER:
                self._overflow = True
                self._json.clear()
            else:
                self._json.extend(chunk)

    def _sse_line(self, raw: bytes) -> None:
        line = raw.strip()
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if not data or data == b"[DONE]":
            return
        try:
            event = json.loads(data)
        except ValueError:
            return
        self._merge(event)
        self.streamed_chars += _streamed_text(event)

    def _merge(self, obj: object) -> None:
        found = usage_in(obj)
        if found is None:
            return
        inp, out = found
        # Counts are cumulative across events (e.g. message_start then message_delta).
        if inp is not None:
            self.input_tokens = max(self.input_tokens or 0, inp)
        if out is not None:
            self.output_tokens = max(self.output_tokens or 0, out)

    def result(self) -> Usage:
        if self.streaming:
            if self._pending:
                self._sse_line(self._pending)
                self._pending = b""
        elif self._json and not self._overflow:
            with contextlib.suppress(ValueError):
                self._merge(json.loads(bytes(self._json)))
        if self.input_tokens is not None or self.output_tokens is not None:
            return Usage(self.input_tokens or 0, self.output_tokens or 0, exact=True)
        return Usage(self.input_estimate, self.streamed_chars // CHARS_PER_TOKEN, exact=False)
