"""Request estimates, response usage for all four API shapes, and model weights (#24)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from honk.proxy.models import ModelCatalog, credits_for, parse_models
from honk.proxy.usage import IMAGE_TOKENS, UsageTracker, inspect_request, usage_in

if TYPE_CHECKING:
    from pathlib import Path


def sse(*events: Any) -> bytes:
    out = b""
    for e in events:
        out += b"data: " + (e if isinstance(e, bytes) else json.dumps(e).encode()) + b"\n\n"
    return out


def feed_in_pieces(tracker: UsageTracker, data: bytes, size: int = 7) -> None:
    """Feed awkward chunk sizes so lines and JSON are split mid-way, as on the wire."""
    for i in range(0, len(data), size):
        tracker.feed(data[i : i + size])


# --------------------------------------------------------------------- requests
def test_inspect_chat_request_reserves_and_injects_usage() -> None:
    body = json.dumps(
        {"model": "m", "stream": True, "max_tokens": 300, "messages": [{"content": "x" * 400}]}
    ).encode()
    info = inspect_request(
        "/v1/chat/completions", body, default_output_tokens=1024, inject_stream_usage=True
    )
    assert (info.model, info.stream, info.output_reserve) == ("m", True, 300)
    assert 100 <= info.input_estimate <= 110
    assert json.loads(info.body)["stream_options"] == {"include_usage": True}
    assert info.token_estimate == info.input_estimate + 300


@pytest.mark.parametrize(
    ("path", "payload", "reserve", "injected"),
    [
        ("/v1/chat/completions", {"model": "m", "stream": True, "stream_options": {}}, 1024, False),
        ("/v1/chat/completions", {"model": "m"}, 1024, False),  # not streaming
        ("/v1/messages", {"model": "m", "stream": True, "max_tokens": 50}, 50, False),
        ("/v1/responses", {"model": "m", "max_output_tokens": 70}, 70, False),
        ("/v1/embeddings", {"model": "e", "input": "hello", "max_tokens": 9}, 0, False),
    ],
)
def test_inspect_variants(path: str, payload: dict[str, Any], reserve: int, injected: bool) -> None:
    body = json.dumps(payload).encode()
    info = inspect_request(path, body, default_output_tokens=1024, inject_stream_usage=True)
    assert info.output_reserve == reserve
    assert (info.body != body) is injected


def test_inspect_non_json_and_images() -> None:
    info = inspect_request(
        "/v1/chat/completions", b"not json" * 10, default_output_tokens=5, inject_stream_usage=True
    )
    assert (info.model, info.input_estimate, info.output_reserve) == (None, 20, 5)
    image = "data:image/png;base64," + "A" * 500_000
    body = json.dumps({"model": "m", "messages": [{"content": [{"image_url": image}]}]}).encode()
    info = inspect_request(
        "/v1/chat/completions", body, default_output_tokens=0, inject_stream_usage=False
    )
    assert info.input_estimate < IMAGE_TOKENS + 50  # flat image cost, not 125k tokens


# -------------------------------------------------------------------- responses
def test_chat_json_response() -> None:
    t = UsageTracker(input_estimate=999, streaming=False)
    body: dict[str, Any] = {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 34}}
    feed_in_pieces(t, json.dumps(body).encode())
    u = t.result()
    assert (u.input_tokens, u.output_tokens, u.exact) == (12, 34, True)


def test_chat_stream_with_include_usage() -> None:
    t = UsageTracker(input_estimate=999, streaming=True)
    feed_in_pieces(
        t,
        sse(
            {"choices": [{"delta": {"content": "Hel"}}]},
            {"choices": [{"delta": {"content": "lo"}}]},
            {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
            b"[DONE]",
        ),
    )
    u = t.result()
    assert (u.input_tokens, u.output_tokens, u.exact) == (5, 2, True)


def test_chat_stream_without_usage_falls_back_to_estimate() -> None:
    t = UsageTracker(input_estimate=40, streaming=True)
    feed_in_pieces(t, sse({"choices": [{"delta": {"content": "x" * 80}}]}, b"[DONE]"))
    u = t.result()
    assert (u.input_tokens, u.output_tokens, u.exact) == (40, 20, False)


def test_embeddings_response() -> None:
    t = UsageTracker(input_estimate=1, streaming=False)
    t.feed(json.dumps({"data": [], "usage": {"prompt_tokens": 8, "total_tokens": 8}}).encode())
    assert (t.result().input_tokens, t.result().output_tokens) == (8, 0)


def test_messages_stream_cumulative_usage() -> None:
    t = UsageTracker(input_estimate=1, streaming=True)
    feed_in_pieces(
        t,
        b"event: message_start\n"
        + sse(
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 25, "output_tokens": 1}},
            }
        )
        + sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}})
        + sse({"type": "message_delta", "usage": {"output_tokens": 15}})
        + sse({"type": "message_stop"}),
        size=11,
    )
    u = t.result()
    assert (u.input_tokens, u.output_tokens) == (25, 15)
    assert t.streamed_chars == 2


def test_responses_api_stream_and_json() -> None:
    t = UsageTracker(input_estimate=1, streaming=True)
    t.feed(
        sse(
            {"type": "response.output_text.delta", "delta": "abc"},
            {
                "type": "response.completed",
                "response": {"usage": {"input_tokens": 9, "output_tokens": 3}},
            },
        )
    )
    t.feed(b'data: {"usage": {"input_tokens": 1}')  # a final line without newline...
    assert (t.result().input_tokens, t.result().output_tokens) == (9, 3)  # ...ignored if bad
    j = UsageTracker(input_estimate=1, streaming=False)
    j.feed(json.dumps({"usage": {"input_tokens": 4, "output_tokens": 6}}).encode())
    assert (j.result().input_tokens, j.result().output_tokens) == (4, 6)


def test_unparseable_and_oversized_bodies() -> None:
    t = UsageTracker(input_estimate=7, streaming=False)
    t.feed(b"<html>oops</html>")
    assert (t.result().input_tokens, t.result().exact) == (7, False)
    big = UsageTracker(input_estimate=3, streaming=False)
    big.feed(b"x" * (20 * 1024 * 1024 + 1))
    big.feed(b"{}")
    assert big.result().exact is False


def test_usage_in_variants() -> None:
    assert usage_in("nope") is None
    assert usage_in({"usage": {"other": 1}}) is None
    assert usage_in({"usage": {"input_tokens": True}}) is None  # bools aren't counts
    assert usage_in({"message": {"usage": {"input_tokens": 3}}}) == (3, None)


# ----------------------------------------------------------------------- models
LISTING: dict[str, Any] = {
    "object": "list",
    "data": [
        {
            "id": "lite-withtools",
            "capabilities": {"chat": True, "tools": True},
            "lane": "standard",
            "pool": "default",
            "credit_weights": {"input": 1, "output": 1},
        },
        {
            "id": "flash",
            "capabilities": {"tools": False},
            "lane": "assist",
            "pool": "default",
            "credit_weights": {"input": 0, "output": 0},
        },
        {"id": "flash-withtools", "credit_weights": {"input": 1, "output": 2}},
        {"id": "no-weights"},
        {"id": "bad", "credit_weights": {"input": "x"}},
        "junk",
    ],
}


def test_parse_models() -> None:
    models = parse_models(LISTING)
    assert set(models) == {"lite-withtools", "flash", "flash-withtools"}
    assert models["flash"].lane == "assist"
    assert models["flash"].tools is False
    assert models["flash-withtools"].tools is None
    assert parse_models([]) == {}


def test_catalog_lookup_order_and_cache(tmp_path: Path) -> None:
    clock = [1000.0]
    cat = ModelCatalog({"lite-withtools": (9, 9)}, tmp_path / "models.json", lambda: clock[0])
    assert cat.weights("anything") == (1, 1)  # nothing known yet
    assert cat.stale()
    assert cat.update(LISTING) == 3
    assert not cat.stale()
    assert cat.weights("lite-withtools") == (9, 9)  # config override wins
    assert cat.weights("flash") == (0, 0)  # zero-weight lane
    assert cat.weights("flash-withtools") == (1, 2)
    assert cat.weights("unknown") == (1, 2)  # conservative: highest seen
    assert cat.knows("flash")
    assert not cat.knows("unknown")
    assert not cat.knows(None)
    assert cat.update({"data": []}) == 0  # an empty listing doesn't wipe what we know

    restarted = ModelCatalog({"default": (5, 5)}, tmp_path / "models.json", lambda: clock[0])
    assert restarted.weights("flash-withtools") == (1, 2)  # from the cache
    assert restarted.weights("unknown") == (5, 5)  # configured default
    clock[0] += 3601
    assert restarted.stale()

    (tmp_path / "models.json").write_text("garbage", encoding="utf-8")
    assert ModelCatalog({}, tmp_path / "models.json", lambda: 0).models == {}


def test_credits_for() -> None:
    assert credits_for((1, 2), 100, 50) == 200
    assert credits_for((0, 0), 100, 50) == 0
