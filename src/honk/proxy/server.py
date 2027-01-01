"""The rate-limit proxy itself (#24): admit, forward, meter, reconcile.

Requests to the metered paths (chat completions, embeddings, messages, responses) go
through the :class:`~honk.proxy.limiter.Limiter`; everything else is passed through
untouched, except that a ``/v1/models`` listing also refreshes the credit weights.

``GET /__honk/usage`` reports the limiter's state as JSON (for honk's status bar and
``honk proxy status``).

API keys are forwarded, never logged or stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import ssl
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import SplitResult, urlsplit

from honk.proxy import http
from honk.proxy.http import ClientResponse, Headers, HttpError, Request, ResponseHead, header
from honk.proxy.limiter import DailyLimitError, Limiter, LimitError, Ticket
from honk.proxy.models import ModelCatalog, credits_for
from honk.proxy.usage import RequestInfo, UsageTracker, inspect_request

if TYPE_CHECKING:
    from honk.config import ProxyConfig

log = logging.getLogger(__name__)

USAGE_PATH = "/__honk/usage"
MODELS_PATH = "/v1/models"
MAX_ERROR_BODY = 64 * 1024
MAX_MODELS_BODY = 8 * 1024 * 1024
AUTH_HEADERS = ("authorization", "x-api-key", "api-key")

# Our dimension names -> the gateway's header suffixes, for proxy-made 429s.
HEADER_DIMENSIONS = {
    "daily_credits": "Credits-Day",
    "concurrency": "Concurrent",
    "tpm": "Tokens-Minute",
    "rpm": "Requests-Minute",
}
ERROR_TYPES = {
    "daily_credits": "credit_limit_exceeded",
    "concurrency": "too_many_concurrent_requests",
    "tpm": "rate_limit_exceeded",
    "rpm": "rate_limit_exceeded",
}


def ssl_context(ca_file: os.PathLike[str] | str | None) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if ca_file is not None:
        ctx.load_verify_locations(cafile=os.fspath(ca_file))
    return ctx


def limit_error_response(
    err: LimitError, limit: int | None
) -> tuple[dict[str, object], list[tuple[str, str]]]:
    """A 429 in the gateway's own format, so clients handle ours and theirs alike.

    Only a burst limit gets a ``Retry-After``: see :func:`without_retry_after`.
    """
    kind = ERROR_TYPES.get(err.dimension, "rate_limit_exceeded")
    suffix = HEADER_DIMENSIONS.get(err.dimension, err.dimension)
    headers = [
        (f"X-RateLimit-Remaining-{suffix}", "0"),
        (f"X-RateLimit-Reset-{suffix}", str(err.retry_after)),
        ("X-Honk-Proxy", "limited"),
    ]
    if limit is not None:
        headers.append((f"X-RateLimit-Limit-{suffix}", str(limit)))
    if not isinstance(err, DailyLimitError):
        headers.append(("Retry-After", str(err.retry_after)))
    body: dict[str, object] = {
        "error": {
            "type": kind,
            "code": kind,
            "message": f"honk proxy: {err}",
            "retry_after_seconds": err.retry_after,
        }
    }
    return body, headers


def without_retry_after(headers: Headers) -> Headers:
    """*headers* for a credit 429, which must not invite the client to wait (#52).

    Goose sleeps for a 429's ``Retry-After``, capped at an hour, before each of three
    retries, so a turn would hang for hours. Without the header it backs off for a few
    seconds and then reports the error. Its retries are refused by this proxy, whose message
    gives the reset time if the gateway's 429 did.
    """
    return [(k, v) for k, v in headers if k.lower() != "retry-after"]


def upstream_429(head: ResponseHead, body: bytes) -> tuple[bool, float | None]:
    """``(is_credit_exhaustion, retry_after)`` for a 429 from the gateway."""
    retry: float | None = None
    kind = message = ""
    with contextlib.suppress(ValueError):
        data = json.loads(body)
        error = cast("dict[str, Any]", data).get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            err = cast("dict[str, Any]", error)
            kind = f"{err.get('type', '')} {err.get('code', '')}".lower()
            message = str(err.get("message", "")).lower()
            value = err.get("retry_after_seconds")
            if isinstance(value, int | float) and not isinstance(value, bool):
                retry = float(value)
    if retry is None and (value := header(head.headers, "retry-after")) is not None:
        with contextlib.suppress(ValueError):
            retry = float(value)
    remaining = header(head.headers, "x-ratelimit-remaining-credits-day")
    credit = "credit" in kind or "credit limit exceeded" in message or remaining == "0"
    return credit, retry


class ProxyServer:
    def __init__(
        self,
        config: ProxyConfig,
        limiter: Limiter,
        catalog: ModelCatalog,
        *,
        ssl_ctx: ssl.SSLContext | None = None,
    ) -> None:
        if not config.upstream:
            raise ValueError("[proxy] upstream is not set")
        self.config = config
        self.upstream: SplitResult = urlsplit(config.upstream)
        if self.upstream.scheme not in ("http", "https") or not self.upstream.hostname:
            raise ValueError(f"[proxy] upstream must be an http(s) URL: {config.upstream!r}")
        self.prefix = self.upstream.path.rstrip("/")
        self.limiter = limiter
        self.catalog = catalog
        self.ssl_ctx = ssl_ctx
        self._models_lock = asyncio.Lock()
        self.served = 0
        self._server: asyncio.Server | None = None

    # ----------------------------------------------------------------- lifecycle
    async def start(self) -> asyncio.Server:
        self._server = await asyncio.start_server(
            self._handle,
            self.config.listen_host,
            self.config.listen_port,
            limit=http.MAX_HEADER_BYTES,
        )
        return self._server

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("proxy not started")
        return int(self._server.sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    # ------------------------------------------------------------------ handling
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        response: ClientResponse | None = None
        try:
            request = await http.read_request(reader)
            if request is None:
                return
            response = ClientResponse(writer, request.method)
            await self.dispatch(request, response)
        except HttpError as exc:
            log.warning("proxy: %s", exc)
            if response is None:
                response = ClientResponse(writer, "GET")
            if not response.started:
                await response.json(exc.status, "Error", {"error": {"message": str(exc)}})
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError) as exc:
            log.warning("proxy: connection problem: %r", exc)
        except Exception:
            log.exception("proxy: unexpected error")
            if response is not None and not response.started:
                with contextlib.suppress(Exception):
                    await response.json(500, "Error", {"error": {"message": "proxy error"}})
        finally:
            self.served += 1
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def dispatch(self, request: Request, response: ClientResponse) -> None:
        if request.path == USAGE_PATH:
            await response.json(200, "OK", self.usage())
            return
        if request.method == "POST" and request.path in self.config.metered_paths:
            await self._metered(request, response)
            return
        await self._passthrough(request, response)

    def usage(self) -> dict[str, object]:
        return {
            **self.limiter.snapshot(),
            "upstream": f"{self.upstream.scheme}://{self.upstream.netloc}",
            "models": {
                m.id: {
                    "weights": [m.input_weight, m.output_weight],
                    "tools": m.tools,
                    "lane": m.lane,
                }
                for m in self.catalog.models.values()
            },
            "models_stale": self.catalog.stale(),
        }

    # ------------------------------------------------------------------ upstream
    def _upstream_headers(self, client: Headers, body_len: int) -> Headers:
        out: Headers = [
            (k, v)
            for k, v in client
            if k.lower() not in http.HOP_BY_HOP
            and k.lower() not in ("host", "content-length", "accept-encoding")
        ]
        if not any(k.lower() in AUTH_HEADERS for k, _ in out) and (
            key := os.environ.get(self.config.api_key_env or "", "")
        ):
            out.append(("Authorization", f"Bearer {key}"))
        out += [
            ("Host", self.upstream.netloc),
            ("Accept-Encoding", "identity"),
            ("Content-Length", str(body_len)),
            ("Connection", "close"),
        ]
        return out

    async def _send(
        self, method: str, target: str, headers: Headers, body: bytes
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, ResponseHead]:
        try:
            reader, writer = await http.open_upstream(self.upstream, self.ssl_ctx)
        except (OSError, TimeoutError) as exc:
            raise HttpError(502, f"cannot reach upstream: {exc!r}") from exc
        try:
            await http.send_request(writer, method, self.prefix + target, headers, body)
            head = await http.read_response_head(reader)
        except BaseException:
            writer.close()
            raise
        return reader, writer, head

    async def _read_all(
        self, reader: asyncio.StreamReader, head: ResponseHead, method: str, cap: int
    ) -> bytes:
        data = bytearray()
        async for chunk in http.iter_body(reader, head, method):
            data.extend(chunk)
            if len(data) > cap:
                raise HttpError(502, "upstream response too large")
        return bytes(data)

    async def _passthrough(self, request: Request, response: ClientResponse) -> None:
        headers = self._upstream_headers(request.headers, len(request.body))
        reader, writer, head = await self._send(
            request.method, request.target, headers, request.body
        )
        try:
            self.limiter.observe(head.headers)
            if request.method == "GET" and request.path == MODELS_PATH and head.status == 200:
                body = await self._read_all(reader, head, request.method, MAX_MODELS_BODY)
                with contextlib.suppress(ValueError):
                    self.catalog.update(json.loads(body))
                await response.start(head.status, head.reason, head.headers)
                await response.write(body)
                await response.end()
                return
            await response.start(head.status, head.reason, head.headers)
            async for chunk in http.iter_body(reader, head, request.method):
                await response.write(chunk)
            await response.end()
        finally:
            writer.close()

    async def refresh_models(self, client_headers: Headers) -> None:
        """Fetch ``/v1/models`` for credit weights, using the client's credentials."""
        async with self._models_lock:
            if not self.catalog.stale():
                return
            auth: Headers = [(k, v) for k, v in client_headers if k.lower() in AUTH_HEADERS]
            try:
                reader, writer, head = await self._send(
                    "GET", MODELS_PATH, self._upstream_headers(auth, 0), b""
                )
                try:
                    body = await self._read_all(reader, head, "GET", MAX_MODELS_BODY)
                finally:
                    writer.close()
                if head.status != 200:
                    log.warning("proxy: %s returned %d", MODELS_PATH, head.status)
                    return
                count = self.catalog.update(json.loads(body))
                log.info("proxy: credit weights for %d models", count)
            except (HttpError, ValueError, OSError, TimeoutError) as exc:
                log.warning("proxy: could not refresh model weights: %s", exc)

    # ------------------------------------------------------------------- metered
    async def _metered(self, request: Request, response: ClientResponse) -> None:
        info = inspect_request(
            request.path,
            request.body,
            default_output_tokens=self.config.default_output_tokens,
            inject_stream_usage=self.config.inject_stream_usage,
        )
        if self.catalog.stale():
            await self.refresh_models(request.headers)
        weights = self.catalog.weights(info.model)
        estimate = credits_for(weights, info.input_estimate, info.output_reserve)
        try:
            ticket = await self.limiter.admit(tokens=info.token_estimate, credits=estimate)
        except LimitError as err:
            await self._reject(err, response)
            return
        try:
            await self._forward_metered(request, info, weights, ticket, response)
        finally:
            ticket.cancel(refund=False)  # no-op after finish(); frees the slot on errors

    async def _reject(self, err: LimitError, response: ClientResponse) -> None:
        body, headers = limit_error_response(err, self.limiter.limit(err.dimension))
        log.warning("proxy: 429 %s: %s", err.dimension, err)
        await response.json(429, "Too Many Requests", body, headers)

    async def _forward_metered(
        self,
        request: Request,
        info: RequestInfo,
        weights: tuple[int, int],
        ticket: Ticket,
        response: ClientResponse,
    ) -> None:
        headers = self._upstream_headers(request.headers, len(info.body))
        deadline = self.limiter.clock() + self.config.max_wait
        attempt = 0
        while True:
            try:
                reader, writer, head = await self._send(
                    request.method, request.target, headers, info.body
                )
            except HttpError:
                ticket.cancel(refund=True)  # nothing reached the gateway
                raise
            self.limiter.observe(head.headers)
            if head.status != 429:
                break
            try:
                body = await self._read_all(reader, head, request.method, MAX_ERROR_BODY)
            finally:
                writer.close()
            credit, retry = upstream_429(head, body)
            wait = 1.0 if retry is None else retry
            if credit:
                self.limiter.block_credits(retry)
            if (
                credit
                or attempt >= self.config.burst_retries
                or self.limiter.clock() + wait > deadline
            ):
                ticket.cancel(refund=True)  # the gateway refused it: nothing was spent
                log.warning("proxy: upstream 429 passed on (credit=%s)", credit)
                passed_on = without_retry_after(head.headers) if credit else head.headers
                await response.start(head.status, head.reason, passed_on)
                await response.write(body)
                await response.end()
                return
            attempt += 1
            log.info("proxy: upstream burst 429, retry %d in %.1fs", attempt, wait)
            await self.limiter.sleep(wait)
            ticket.add_attempt()

        tracker = UsageTracker(info.input_estimate, streaming=info.stream)
        try:
            await response.start(head.status, head.reason, head.headers)
            async for chunk in http.iter_body(reader, head, request.method):
                tracker.feed(chunk)
                await response.write(chunk)
            await response.end()
        finally:
            writer.close()
            # Even a stream cut short has spent tokens: count what we saw.
            usage = tracker.result()
            if head.status >= 400 and not usage.exact:
                usage.input_tokens = usage.output_tokens = 0  # an error: likely not billed
            spent = credits_for(weights, usage.input_tokens, usage.output_tokens)
            ticket.finish(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                credits=spent,
                model=info.model,
                path=info.path,
            )
            log.info(
                "proxy: %s %s %s -> %d in=%d out=%d credits=%d%s",
                request.method,
                info.path,
                info.model or "?",
                head.status,
                usage.input_tokens,
                usage.output_tokens,
                spent,
                "" if usage.exact else " (estimated)",
            )


async def serve(config: ProxyConfig, limiter: Limiter, catalog: ModelCatalog) -> None:
    """Run the proxy until cancelled."""
    server = ProxyServer(
        config, limiter, catalog, ssl_ctx=ssl_context(config.ca_file) if config.ca_file else None
    )
    srv = await server.start()
    log.info("honk proxy on %s -> %s", config.base_url, config.upstream)
    async with srv:
        await srv.serve_forever()
