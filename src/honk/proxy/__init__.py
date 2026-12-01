"""Local rate-limit proxy for an OpenAI-compatible LLM gateway (#24).

Keeps every client of one gateway key (honk's goose, goose in other apps, …) within
requests/minute, tokens/minute, concurrency and a rolling-24h credit budget:

* :mod:`honk.proxy.limiter`: admission control (pure; injectable clock).
* :mod:`honk.proxy.ledger`: persistent rolling-24h credit ledger (SQLite).
* :mod:`honk.proxy.usage`: request estimates and actual usage from responses.
* :mod:`honk.proxy.models`: per-model credit weights from ``/v1/models``.
* :mod:`honk.proxy.http`: minimal stdlib HTTP/1.1 plumbing (server + upstream client).
* :mod:`honk.proxy.server`: the proxy itself.
"""
