# ADR-0003: A local proxy enforces the gateway's rate limits

- **Status:** Accepted
- **Date:** 2026-11-30, amended 2027-01-01 (#52: points 2 and 6)
- **Deciders:** dcode (#24)

## Context

The work LLM gateway enforces four quotas per API key: requests per minute, tokens per
minute, concurrent requests, and a rolling-24h credit budget. Credits are tokens times a
per-model weight; some models (the "assist" lane) are free. Quota tiers can change, and an
exception to a higher tier is pending.

Exceeding a quota returns a 429. Goose treats repeated 429s as failures, so a long agent
turn can die midway. Goose also runs from Obsidian on the same key, and the user still
wants to pick any model the gateway offers.

The laptop is locked down: no new third-party dependencies.

## Decision

`honk proxy serve` is a small reverse proxy on loopback, in front of the gateway. Every
client (goose under honk, goose in Obsidian) points at it with a provider host variable
(`OPENAI_HOST` by default).

1. **Meter by actual usage.** Before a request goes upstream, the proxy reserves an
   estimate (text/4 plus the requested output tokens). It reconciles to the response's
   `usage`, which it reads from JSON or the SSE stream without changing the bytes. For
   streamed chat completions it asks for `stream_options.include_usage`.
2. **Waiting vs failing.** Per-minute limits and concurrency *wait*, up to `max_wait`.
   The daily credit budget *fails fast* with a 429, because waiting hours is useless.
   A credit 429, ours or the gateway's passed on, carries **no `Retry-After`**: goose sleeps
   for it (capped at an hour) before each of three retries, so the turn hung instead of
   failing. Without it goose gives up after about 7 s and shows the message of the proxy's
   last refusal, which says when the credits reset if the gateway did.
3. **The gateway is authoritative.** Limits from its `X-RateLimit-*` headers replace the
   configured ones (with a logged warning). A `Remaining: 0` blocks that dimension until
   its `Reset`. A credit 429 from upstream blocks paid requests until `retry_after`.
4. **Burst 429s are absorbed.** A concurrency/TPM/RPM 429 from upstream is retried after
   `Retry-After`, `burst_retries` times within `max_wait`; each attempt counts as a request.
5. **Weights come from the gateway.** `/v1/models` `credit_weights` are fetched with the
   client's own key and cached. `[proxy.multipliers]` overrides them. Unknown models are
   charged the highest weight seen.
6. **The proxy's own 429s look like the gateway's**: the same error body and headers (except
   `Retry-After` on a credit 429, see 2), plus `X-Honk-Proxy: limited`. HTTP 402, which goose
   never retries, was considered for credits, but goose replaces its message with a generic
   "add more credits" and drops the reset time.
7. **Stdlib only**: asyncio HTTP/1.1 with one request per connection. TLS is via `ssl` with
   an optional `ca_file`, and `HTTPS_PROXY` is reached via `CONNECT`.
8. **Daily credits survive restarts** in a SQLite ledger in the state dir.
9. **No secrets stored.** Keys pass through. `api_key_env` is read from the environment
   only when a client sends none. Keys never reach logs, the ledger or the launchd plist.
10. **Listens on loopback only** (config validation refuses anything else).

## Consequences

- One shared budget per key, as long as every client goes through the proxy. Traffic that
  bypasses it is still caught by the gateway's headers, but only after the fact.
- Estimates can be wrong by a few percent until reconciled; `safety_margin` (5%) absorbs it.
- HTTP/1.1 with `Connection: close` costs a TLS handshake per request. That is negligible
  against LLM latency, and much simpler than connection pooling.
- The per-pool budget is not modelled: every documented pool is `default`. If pools
  diverge, the windows need keying by pool.
