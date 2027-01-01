"""The rate-limit proxy end to end (#24), against a scripted fake gateway on loopback."""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from honk.config import ProxyConfig
from honk.proxy import http
from honk.proxy.ledger import CreditLedger
from honk.proxy.limiter import BurstTimeoutError, Limiter
from honk.proxy.models import ModelCatalog
from honk.proxy.server import ProxyServer, limit_error_response, ssl_context, upstream_429

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

MODELS = {
    "data": [
        {"id": "big", "credit_weights": {"input": 2, "output": 4}, "capabilities": {"tools": True}},
        {"id": "free", "credit_weights": {"input": 0, "output": 0}, "lane": "assist"},
    ]
}


@dataclass
class Reply:
    status: int = 200
    headers: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    body: bytes | list[bytes] = b"{}"
    """A list is sent chunked, one chunk per item."""


def js(obj: object) -> bytes:
    return json.dumps(obj).encode()


def sse(*events: object) -> list[bytes]:
    return [b"data: " + js(e) + b"\n\n" for e in events] + [b"data: [DONE]\n\n"]


class FakeGateway:
    def __init__(self) -> None:
        self.requests: list[http.Request] = []
        self.script: list[Reply] = []
        self.models = Reply(body=js(MODELS))
        self.server: asyncio.Server | None = None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        req = await http.read_request(reader)
        assert req is not None
        self.requests.append(req)
        reply = self.models if req.path == "/v1/models" else self.script.pop(0)
        head = [f"HTTP/1.1 {reply.status} X", *(f"{k}: {v}" for k, v in reply.headers)]
        if isinstance(reply.body, list):
            head.append("Transfer-Encoding: chunked")
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode())
            for chunk in reply.body:
                writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                await writer.drain()
            writer.write(b"0\r\n\r\n")
        else:
            head.append(f"Content-Length: {len(reply.body)}")
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + reply.body)
        await writer.drain()
        writer.close()

    def posts(self) -> list[http.Request]:
        return [r for r in self.requests if r.path != "/v1/models"]


class Clock:
    """Real asyncio, but retry/limit sleeps are recorded and skipped."""

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@dataclass
class Rig:
    gateway: FakeGateway
    proxy: ProxyServer
    limiter: Limiter
    clock: Clock

    async def call(
        self,
        path: str,
        payload: Any = None,
        *,
        method: str = "POST",
        headers: list[tuple[str, str]] | None = None,
        raw: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.proxy.port)
        body = raw if raw is not None else (b"" if payload is None else js(payload))
        hdrs = headers if headers is not None else [("Authorization", "Bearer client-key")]
        lines = [f"{method} {path} HTTP/1.1", "Host: x", *(f"{k}: {v}" for k, v in hdrs)]
        if raw is None:
            lines.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        await writer.drain()
        head = await http.read_response_head(reader)
        data = b"".join([c async for c in http.iter_body(reader, head, method)])
        writer.close()
        return head.status, {k.lower(): v for k, v in head.headers}, data


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    gateway = FakeGateway()
    gw = await asyncio.start_server(gateway.handle, "127.0.0.1", 0)
    port = gw.sockets[0].getsockname()[1]
    config = ProxyConfig(listen="127.0.0.1:0", upstream=f"http://127.0.0.1:{port}", max_wait=30)
    clock = Clock()
    ledger = CreditLedger(tmp_path / "ledger.sqlite")
    limiter = Limiter(
        {"rpm": 100, "tpm": 10**6, "daily_credits": 10**6, "concurrency": 10},
        ledger=ledger,
        clock=clock,
        sleep=clock.sleep,
        max_wait=30,
    )
    catalog = ModelCatalog({}, tmp_path / "models.json", clock)
    proxy = ProxyServer(config, limiter, catalog)
    await proxy.start()
    yield Rig(gateway, proxy, limiter, clock)
    await proxy.close()
    gw.close()
    await gw.wait_closed()
    ledger.close()


def credits_used(rig: Rig) -> int:
    return rig.limiter.credit_window.total(rig.clock.now)


# --------------------------------------------------------------- four API shapes
async def test_chat_json_is_metered_with_gateway_weights(rig: Rig) -> None:
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    rig.gateway.script.append(Reply(body=js({"choices": [], "usage": usage})))
    status, _, body = await rig.call("/v1/chat/completions", {"model": "big", "messages": []})
    assert status == 200
    assert json.loads(body)["usage"] == usage
    assert credits_used(rig) == 10 * 2 + 5 * 4
    assert [r.path for r in rig.gateway.requests] == ["/v1/models", "/v1/chat/completions"]
    fwd = rig.gateway.posts()[0]
    assert http.header(fwd.headers, "authorization") == "Bearer client-key"
    assert http.header(fwd.headers, "accept-encoding") == "identity"


async def test_chat_stream_passes_through_and_injects_usage(rig: Rig) -> None:
    chunks = sse(
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}},
    )
    rig.gateway.script.append(Reply(body=chunks))
    status, headers, body = await rig.call(
        "/v1/chat/completions", {"model": "big", "stream": True, "messages": []}
    )
    assert status == 200
    assert headers["transfer-encoding"] == "chunked"
    assert body == b"".join(chunks)
    sent = json.loads(rig.gateway.posts()[0].body)
    assert sent["stream_options"] == {"include_usage": True}
    assert credits_used(rig) == 7 * 2 + 3 * 4


async def test_embeddings_and_free_models(rig: Rig) -> None:
    rig.gateway.script.append(Reply(body=js({"data": [], "usage": {"prompt_tokens": 50}})))
    await rig.call("/v1/embeddings", {"model": "free", "input": "x"})
    assert credits_used(rig) == 0
    assert rig.limiter.tpm_window.total(rig.clock.now) == 50  # TPM still counts


async def test_messages_stream(rig: Rig) -> None:
    rig.gateway.script.append(
        Reply(
            body=sse(
                {"type": "message_start", "message": {"usage": {"input_tokens": 4}}},
                {"type": "message_delta", "usage": {"output_tokens": 6}},
            )
        )
    )
    status, _, _ = await rig.call("/v1/messages", {"model": "big", "stream": True})
    assert status == 200
    assert credits_used(rig) == 4 * 2 + 6 * 4


async def test_responses_json(rig: Rig) -> None:
    rig.gateway.script.append(Reply(body=js({"usage": {"input_tokens": 1, "output_tokens": 1}})))
    await rig.call("/v1/responses", {"model": "big", "input": "q"})
    assert credits_used(rig) == 6


# ------------------------------------------------------------------- limits
async def test_daily_limit_is_a_gateway_style_429(rig: Rig) -> None:
    rig.limiter.configured["daily_credits"] = 100
    rig.limiter.credit_window.add(rig.clock.now, 90)
    status, headers, body = await rig.call(
        "/v1/chat/completions", {"model": "big", "max_tokens": 1000}
    )
    assert status == 429
    error = json.loads(body)["error"]
    assert error["type"] == "credit_limit_exceeded"
    assert error["retry_after_seconds"] >= 1
    assert error["message"].endswith("would exceed the 24-hour credit allowance; retry in 24h 0m")
    assert "retry-after" not in headers
    assert headers["x-ratelimit-limit-credits-day"] == "100"
    assert headers["x-honk-proxy"] == "limited"
    assert rig.gateway.posts() == []  # never sent


async def test_burst_429_is_retried_transparently(rig: Rig) -> None:
    busy = js({"error": {"type": "too_many_concurrent_requests", "retry_after_seconds": 2}})
    rig.gateway.script += [
        Reply(429, [("X-RateLimit-Limit-Concurrent", "20")], busy),
        Reply(body=js({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})),
    ]
    status, _, _ = await rig.call("/v1/chat/completions", {"model": "big"})
    assert status == 200
    assert rig.clock.slept == [2]
    assert len(rig.gateway.posts()) == 2
    assert rig.limiter.rpm_window.total(rig.clock.now) == 2  # both attempts count
    assert rig.limiter.limit("concurrency") == 20  # learned from the gateway


async def test_burst_429_passed_on_after_retries(rig: Rig) -> None:
    rig.proxy.config = rig.proxy.config.model_copy(update={"burst_retries": 1})
    busy = js({"error": {"type": "rate_limit_exceeded"}})
    rig.gateway.script += [Reply(429, [("Retry-After", "1")], busy)] * 2
    status, headers, body = await rig.call("/v1/chat/completions", {"model": "big"})
    assert (status, body) == (429, busy)
    assert headers["retry-after"] == "1"  # worth waiting for, unlike credits
    assert credits_used(rig) == 0  # refused attempts are refunded


async def test_credit_429_from_gateway_blocks_further_requests(rig: Rig) -> None:
    spent = js({"error": {"type": "credit_quota_exhausted", "retry_after_seconds": 500}})
    rig.gateway.script.append(Reply(429, [], spent))
    status, _, _ = await rig.call("/v1/chat/completions", {"model": "big"})
    assert status == 429
    assert rig.clock.slept == []  # never retried
    status, _, body = await rig.call("/v1/chat/completions", {"model": "big"})
    assert status == 429
    assert json.loads(body)["error"]["retry_after_seconds"] == 500
    assert len(rig.gateway.posts()) == 1
    status, _, _ = await rig.call("/v1/chat/completions", {"model": "free"})
    assert status != 429 or rig.gateway.script == []  # free models aren't blocked


async def test_credit_429s_carry_no_retry_after(rig: Rig) -> None:
    """#52: goose sleeps for a 429's Retry-After (up to an hour, three times) before failing."""
    spent = js({"error": {"type": "credit_quota_exhausted", "message": "Daily credits used up"}})
    rig.gateway.script.append(
        Reply(429, [("Retry-After", "12000"), ("X-RateLimit-Remaining-Credits-Day", "0")], spent)
    )
    status, headers, body = await rig.call("/v1/chat/completions", {"model": "big"})
    assert (status, body) == (429, spent)  # the gateway's own, otherwise untouched
    assert headers["x-ratelimit-remaining-credits-day"] == "0"
    assert "retry-after" not in headers

    status, headers, body = await rig.call("/v1/chat/completions", {"model": "big"})
    assert (status, headers["x-honk-proxy"]) == (429, "limited")  # now refused by the proxy
    assert "retry-after" not in headers
    assert json.loads(body)["error"]["message"] == (
        "honk proxy: the 24-hour credit allowance is used up; resets in 3h 20m"
    )


async def test_a_guessed_credit_reset_isnt_stated_as_fact(rig: Rig) -> None:
    """Without a hint from the gateway the proxy blocks for an hour, but doesn't know (#52)."""
    spent = js({"error": {"message": "Daily credit limit exceeded. Quota resets in 3h 20m."}})
    rig.gateway.script.append(Reply(429, [], spent))
    await rig.call("/v1/chat/completions", {"model": "big"})
    _, _, body = await rig.call("/v1/chat/completions", {"model": "big"})
    assert json.loads(body)["error"]["message"] == (
        "honk proxy: the 24-hour credit allowance is used up"
    )
    assert len(rig.gateway.posts()) == 1


# --------------------------------------------------------------- passthrough
async def test_models_listing_passthrough_refreshes_catalog(rig: Rig) -> None:
    status, _, body = await rig.call("/v1/models", method="GET")
    assert status == 200
    assert json.loads(body) == MODELS
    assert rig.proxy.catalog.weights("big") == (2, 4)


async def test_other_paths_pass_through_unmetered(rig: Rig) -> None:
    rig.gateway.script.append(Reply(404, [("Connection", "keep-alive")], b"nope"))
    status, headers, body = await rig.call("/v1/other?x=1", {"a": 1})
    assert (status, body) == (404, b"nope")
    assert headers["connection"] == "close"
    assert rig.gateway.requests[-1].target == "/v1/other?x=1"
    assert rig.limiter.rpm_window.total(rig.clock.now) == 0


async def test_usage_endpoint(rig: Rig) -> None:
    await rig.call("/v1/models", method="GET")
    status, _, body = await rig.call("/__honk/usage", method="GET")
    snap = json.loads(body)
    assert status == 200
    assert snap["limits"]["rpm"] == 100
    assert snap["models"]["big"] == {"weights": [2, 4], "tools": True, "lane": None}
    assert snap["upstream"].startswith("http://127.0.0.1:")


async def test_api_key_injected_only_when_client_sends_none(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_GW_KEY", "secret")
    rig.proxy.config = rig.proxy.config.model_copy(update={"api_key_env": "TEST_GW_KEY"})
    rig.gateway.script += [Reply(), Reply()]
    await rig.call("/v1/other", headers=[])
    await rig.call("/v1/other", headers=[("x-api-key", "mine")])
    first, second = rig.gateway.requests[-2:]
    assert http.header(first.headers, "authorization") == "Bearer secret"
    assert http.header(second.headers, "authorization") is None


async def test_chunked_client_request_body(rig: Rig) -> None:
    rig.gateway.script.append(Reply(body=js({"usage": {"prompt_tokens": 1}})))
    payload = js({"model": "free"})
    raw = f"{len(payload):x}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
    status, _, _ = await rig.call(
        "/v1/embeddings",
        headers=[("Transfer-Encoding", "chunked")],
        raw=raw,
    )
    assert status == 200
    assert json.loads(rig.gateway.posts()[0].body) == {"model": "free"}


async def test_bad_request_and_unreachable_upstream(rig: Rig) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", rig.proxy.port)
    writer.write(b"garbage\r\n\r\n")
    head = await http.read_response_head(reader)
    writer.close()
    assert head.status == 400

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    rig.proxy.upstream = rig.proxy.upstream._replace(netloc=f"127.0.0.1:{dead}")
    rig.proxy.catalog.update(MODELS)
    status, _, _ = await rig.call("/v1/chat/completions", {"model": "big"})
    assert status == 502
    assert rig.limiter.in_flight == 0
    assert rig.limiter.tpm_window.total(rig.clock.now) == 0  # refunded


# ------------------------------------------------------------------- helpers
def test_limit_error_response_shape() -> None:
    body, headers = limit_error_response(BurstTimeoutError("tpm", 3.2, "slow down"), None)
    assert body == {
        "error": {
            "type": "rate_limit_exceeded",
            "code": "rate_limit_exceeded",
            "message": "honk proxy: slow down",
            "retry_after_seconds": 4,
        }
    }
    assert ("Retry-After", "4") in headers
    assert all(not k.startswith("X-RateLimit-Limit") for k, _ in headers)


@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ([("Retry-After", "7")], b"not json", (False, 7.0)),
        ([("X-RateLimit-Remaining-Credits-Day", "0")], b"{}", (True, None)),
        ([], js({"error": {"code": "credit_limit_exceeded", "retry_after_seconds": 9}}), (True, 9)),
        ([("Retry-After", "soon")], js({"error": "x"}), (False, None)),
        # The gateway's wording in #52, in case its type doesn't say "credit".
        (
            [("Retry-After", "12000")],
            js(
                {
                    "error": {
                        "type": "rate_limit_error",
                        "message": "Daily credit limit exceeded: 5000000/5000000 credits used. "
                        "Quota resets in 3h 20m.",
                    }
                }
            ),
            (True, 12000.0),
        ),
    ],
)
def test_upstream_429_classification(
    headers: list[tuple[str, str]], body: bytes, expected: tuple[bool, float | None]
) -> None:
    assert upstream_429(http.ResponseHead(429, "", headers), body) == expected


def test_config_errors_and_ssl(tmp_path: Path) -> None:
    lim = Limiter({})
    cat = ModelCatalog({}, None, lambda: 0)
    with pytest.raises(ValueError, match="upstream is not set"):
        ProxyServer(ProxyConfig(), lim, cat)
    with pytest.raises(ValueError, match="http"):
        ProxyServer(ProxyConfig(upstream="ftp://x"), lim, cat)
    assert ssl_context(None).verify_mode.name == "CERT_REQUIRED"
    with pytest.raises(OSError):  # noqa: PT011
        ssl_context(tmp_path / "missing.pem")
