"""Minimal HTTP/1.1 plumbing on asyncio streams (standard library only).

Just enough for a local reverse proxy: one request per connection
(``Connection: close``) on both sides, request bodies by ``Content-Length`` or
chunked encoding, response bodies streamed through unchanged, and TLS to the upstream,
optionally through an ``HTTPS_PROXY`` (``CONNECT`` tunnel, honouring ``NO_PROXY``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable

MAX_HEADER_BYTES = 64 * 1024
MAX_REQUEST_BODY = 64 * 1024 * 1024
READ_CHUNK = 64 * 1024
CONNECT_TIMEOUT = 30.0
IDLE_TIMEOUT = 300.0
"""Longest gap between upstream bytes (a stream can run longer overall)."""

HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

type Headers = list[tuple[str, str]]


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def header(headers: Iterable[tuple[str, str]], name: str) -> str | None:
    lname = name.lower()
    return next((v for k, v in headers if k.lower() == lname), None)


@dataclass(slots=True)
class Request:
    method: str
    target: str
    headers: Headers
    body: bytes = b""

    @property
    def path(self) -> str:
        return self.target.split("?", 1)[0]


@dataclass(slots=True)
class ResponseHead:
    status: int
    reason: str
    headers: Headers = field(default_factory=list[tuple[str, str]])


def _parse_headers(lines: list[str]) -> Headers:
    out: Headers = []
    for line in lines:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep or not name or name != name.strip():
            raise HttpError(400, f"bad header line: {line[:80]!r}")
        out.append((name, value.strip()))
    return out


async def _read_head(reader: asyncio.StreamReader) -> list[str] | None:
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        if not exc.partial.strip():
            return None
        raise HttpError(400, "incomplete request head") from exc
    except asyncio.LimitOverrunError as exc:
        raise HttpError(431, "request head too large") from exc
    return raw.decode("latin-1").split("\r\n")[:-2]


async def iter_chunked(reader: asyncio.StreamReader) -> AsyncIterator[bytes]:
    while True:
        size_line = await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
        if not size_line:
            raise HttpError(502, "truncated chunked body")
        try:
            size = int(size_line.split(b";", 1)[0].strip(), 16)
        except ValueError as exc:
            raise HttpError(502, "bad chunk size") from exc
        if size == 0:
            while await reader.readline() not in (b"\r\n", b"\n", b""):
                pass  # trailers: ignored
            return
        data = await asyncio.wait_for(reader.readexactly(size + 2), IDLE_TIMEOUT)
        yield data[:-2]


async def read_request(reader: asyncio.StreamReader) -> Request | None:
    """The next request on a client connection, or None at a clean EOF."""
    lines = await _read_head(reader)
    if lines is None:
        return None
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise HttpError(400, "bad request line")
    method, target, _ = parts
    headers = _parse_headers(lines[1:])
    body = b""
    if (header(headers, "transfer-encoding") or "").lower().endswith("chunked"):
        chunks = bytearray()
        async for chunk in iter_chunked(reader):
            chunks.extend(chunk)
            if len(chunks) > MAX_REQUEST_BODY:
                raise HttpError(413, "request body too large")
        body = bytes(chunks)
    elif (length := header(headers, "content-length")) is not None:
        try:
            size = int(length)
        except ValueError as exc:
            raise HttpError(400, "bad Content-Length") from exc
        if size < 0 or size > MAX_REQUEST_BODY:
            raise HttpError(413, "request body too large")
        body = await reader.readexactly(size)
    return Request(method.upper(), target, headers, body)


def _proxy_for(url: SplitResult) -> SplitResult | None:
    """The forward proxy to use for an https upstream, from the environment."""
    host = url.hostname or ""
    if urllib.request.proxy_bypass(host):
        return None
    proxy = urllib.request.getproxies().get("https")
    return urlsplit(proxy) if proxy else None


async def open_upstream(
    url: SplitResult, ssl_context: ssl.SSLContext | None
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    host = url.hostname or ""
    tls = url.scheme == "https"
    port = url.port or (443 if tls else 80)
    proxy = _proxy_for(url) if tls else None
    if proxy is None:
        return await asyncio.wait_for(
            asyncio.open_connection(
                host,
                port,
                ssl=(ssl_context or ssl.create_default_context()) if tls else None,
                server_hostname=host if tls else None,
            ),
            CONNECT_TIMEOUT,
        )
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(proxy.hostname, proxy.port or 3128), CONNECT_TIMEOUT
    )
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if proxy.username:
        creds = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
        lines.append(f"Proxy-Authorization: Basic {base64.b64encode(creds.encode()).decode()}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    await writer.drain()
    head = await _read_head(reader)
    status = head[0].split(" ")[1] if head else ""
    if status != "200":
        writer.close()
        raise HttpError(502, f"proxy CONNECT to {host}:{port} failed: {head[0] if head else 'EOF'}")
    await writer.start_tls(ssl_context or ssl.create_default_context(), server_hostname=host)
    return reader, writer


async def send_request(
    writer: asyncio.StreamWriter, method: str, target: str, headers: Headers, body: bytes
) -> None:
    lines = [f"{method} {target} HTTP/1.1", *(f"{k}: {v}" for k, v in headers)]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
    await writer.drain()


async def read_response_head(reader: asyncio.StreamReader) -> ResponseHead:
    while True:
        lines = await asyncio.wait_for(_read_head(reader), IDLE_TIMEOUT)
        if lines is None:
            raise HttpError(502, "upstream closed the connection")
        parts = lines[0].split(" ", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise HttpError(502, f"bad upstream status line: {lines[0][:80]!r}")
        status = int(parts[1])
        if status == 100:
            continue
        return ResponseHead(status, parts[2] if len(parts) > 2 else "", _parse_headers(lines[1:]))


def has_body(method: str, status: int) -> bool:
    return method != "HEAD" and status >= 200 and status not in (204, 304)


async def iter_body(
    reader: asyncio.StreamReader, head: ResponseHead, method: str
) -> AsyncIterator[bytes]:
    """The upstream response body, de-chunked, as it arrives."""
    if not has_body(method, head.status):
        return
    if (header(head.headers, "transfer-encoding") or "").lower().endswith("chunked"):
        async for chunk in iter_chunked(reader):
            yield chunk
        return
    length = header(head.headers, "content-length")
    remaining = int(length) if length is not None and length.isdigit() else None
    while remaining is None or remaining > 0:
        size = READ_CHUNK if remaining is None else min(READ_CHUNK, remaining)
        data = await asyncio.wait_for(reader.read(size), IDLE_TIMEOUT)
        if not data:
            if remaining:
                raise HttpError(502, "upstream body ended early")
            return
        if remaining is not None:
            remaining -= len(data)
        yield data


class ClientResponse:
    """Writes a response to the local client: head, then chunked body."""

    def __init__(self, writer: asyncio.StreamWriter, method: str) -> None:
        self.writer = writer
        self.method = method
        self.started = False
        self._chunked = False

    async def start(self, status: int, reason: str, headers: Iterable[tuple[str, str]]) -> None:
        kept = [
            (k, v)
            for k, v in headers
            if k.lower() not in HOP_BY_HOP and k.lower() != "content-length"
        ]
        self._chunked = has_body(self.method, status)
        extra = [("Transfer-Encoding", "chunked")] if self._chunked else [("Content-Length", "0")]
        lines = [
            f"HTTP/1.1 {status} {reason or 'OK'}",
            *(f"{k}: {v}" for k, v in [*kept, *extra, ("Connection", "close")]),
        ]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        self.started = True
        await self.writer.drain()

    async def write(self, data: bytes) -> None:
        if self._chunked and data:
            self.writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            await self.writer.drain()

    async def end(self) -> None:
        if self._chunked:
            self.writer.write(b"0\r\n\r\n")
            await self.writer.drain()

    async def json(
        self, status: int, reason: str, payload: object, headers: Iterable[tuple[str, str]] = ()
    ) -> None:
        await self.start(status, reason, [("Content-Type", "application/json"), *headers])
        await self.write(json.dumps(payload).encode())
        await self.end()
