"""HTTP/1.1 parsing edge cases and the forward-proxy CONNECT path (#24)."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import pytest

from honk.proxy import http


def stream(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


async def collect(reader: asyncio.StreamReader, head: http.ResponseHead, method: str) -> bytes:
    return b"".join([c async for c in http.iter_body(reader, head, method)])


@pytest.mark.parametrize(
    ("raw", "status"),
    [
        (b"GET / HTTP/1.1\r\nbad header\r\n\r\n", 400),
        (b"GET / HTTP/1.1\r\n x: y\r\n\r\n", 400),
        (b"GET / HTTP/1.1\r\nHost: x", 400),  # incomplete head
        (b"POST / HTTP/1.1\r\nContent-Length: nope\r\n\r\n", 400),
        (b"POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n", 413),
        (b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", 502),
        (b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n", 502),
    ],
)
async def test_bad_requests(raw: bytes, status: int) -> None:
    with pytest.raises(http.HttpError) as info:
        await http.read_request(stream(raw))
    assert info.value.status == status


async def test_request_variants() -> None:
    assert await http.read_request(stream(b"")) is None
    req = await http.read_request(
        stream(
            b"post /a?b=1 HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3;ext=1\r\nabc\r\n0\r\nTrailer: x\r\n\r\n"
        )
    )
    assert req is not None
    assert (req.method, req.path, req.body) == ("POST", "/a", b"abc")


async def test_oversized_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http, "MAX_REQUEST_BODY", 2)
    with pytest.raises(http.HttpError):
        await http.read_request(
            stream(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n")
        )
    reader = asyncio.StreamReader(limit=16)
    reader.feed_data(b"GET / HTTP/1.1\r\n" + b"X" * 64)
    with pytest.raises(http.HttpError) as info:
        await http.read_request(reader)
    assert info.value.status == 431


async def test_response_heads_and_bodies() -> None:
    reader = stream(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 204\r\n\r\n")
    head = await http.read_response_head(reader)
    assert (head.status, head.reason) == (204, "")
    assert await collect(reader, head, "GET") == b""
    with pytest.raises(http.HttpError, match="closed"):
        await http.read_response_head(stream(b""))
    with pytest.raises(http.HttpError, match="status line"):
        await http.read_response_head(stream(b"nonsense\r\n\r\n"))

    # No length: read to EOF. Short body: error.
    assert await collect(stream(b"abc"), http.ResponseHead(200, ""), "GET") == b"abc"
    short = http.ResponseHead(200, "", [("Content-Length", "10")])
    with pytest.raises(http.HttpError, match="early"):
        await collect(stream(b"abc"), short, "GET")
    assert await collect(stream(b"abc"), http.ResponseHead(200, ""), "HEAD") == b""


class Sink:
    """Just enough of a StreamWriter for ClientResponse."""

    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None


async def test_client_response_without_body() -> None:
    sink = Sink()
    resp = http.ClientResponse(sink, "HEAD")  # type: ignore[arg-type]
    await resp.start(200, "", [("Content-Length", "5"), ("Keep-Alive", "x")])
    await resp.write(b"ignored")
    await resp.end()
    assert sink.data == b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


# ------------------------------------------------------------- CONNECT tunnel
async def test_proxy_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    assert http._proxy_for(urlsplit("https://gw.example")) is None  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setenv("HTTPS_PROXY", "http://user:p%40ss@corp:8080")
    monkeypatch.setenv("NO_PROXY", "internal.example")
    proxy = http._proxy_for(urlsplit("https://gw.example"))  # pyright: ignore[reportPrivateUsage]
    assert proxy is not None
    assert (proxy.hostname, proxy.port) == ("corp", 8080)
    assert http._proxy_for(urlsplit("https://internal.example")) is None  # pyright: ignore[reportPrivateUsage]


async def test_connect_refused_by_forward_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bytes] = []

    async def fake_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(fake_proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    for var in ("https_proxy", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", f"http://user:pw@127.0.0.1:{port}")
    try:
        with pytest.raises(http.HttpError, match="403"):
            await http.open_upstream(urlsplit("https://gw.example"), None)
    finally:
        server.close()
        await server.wait_closed()
    assert seen[0].startswith(b"CONNECT gw.example:443 HTTP/1.1\r\n")
    assert b"Proxy-Authorization: Basic dXNlcjpwdw==" in seen[0]
