from __future__ import annotations

from typing import Any

import pytest

from honk.agent.apps import McpApp, parse_mcp_app

GOOD = {
    "goose": {
        "mcpApp": {
            "resourceUri": "ui://weather/forecast",
            "extensionName": "weather",
            "toolName": "weather__render",
        },
        "messageId": "m1",
    },
    "otherNamespace": {"x": 1},
}


def test_parses_goose_mcp_app() -> None:
    app = parse_mcp_app(GOOD, tool_call_id="t1", title="Render forecast")
    assert app == McpApp(
        resource_uri="ui://weather/forecast",
        extension_name="weather",
        tool_name="weather__render",
        tool_call_id="t1",
        title="Render forecast",
    )
    assert app is not None
    assert app.label == "Render forecast"


def _with(app: Any) -> dict[str, Any]:
    return {"goose": {"mcpApp": app}}


@pytest.mark.parametrize(
    "meta",
    [
        None,
        "string",
        [GOOD],
        {},
        {"goose": None},
        {"goose": "x"},
        {"goose": {"toolCall": {"toolName": "x"}}},
        _with(None),
        _with(["ui://a"]),
        _with({"extensionName": "weather"}),
        _with({"resourceUri": 42, "extensionName": "weather"}),
        _with({"resourceUri": "https://evil.example/", "extensionName": "weather"}),
        _with({"resourceUri": "file:///etc/passwd", "extensionName": "weather"}),
        _with({"resourceUri": "ui://", "extensionName": "weather"}),
        _with({"resourceUri": "ui://a/b"}),
        _with({"resourceUri": "ui://a/b", "extensionName": "  "}),
        _with({"resourceUri": "ui://a/b", "extensionName": 7}),
        # Not under goose's namespace: an MCP server's own metadata is not trusted.
        {"mcpApp": {"resourceUri": "ui://a/b", "extensionName": "x"}},
    ],
)
def test_malformed_metadata_is_ignored(meta: object) -> None:
    assert parse_mcp_app(meta, tool_call_id="t") is None


def test_optional_tool_name_and_label_fallbacks() -> None:
    app = parse_mcp_app(
        _with({"resourceUri": "ui://a/b", "extensionName": "x", "toolName": 3}), tool_call_id="t"
    )
    assert app is not None
    assert app.tool_name == ""
    assert app.label == "ui://a/b"
    named = parse_mcp_app(
        _with({"resourceUri": "ui://a/b", "extensionName": "x", "toolName": "x__y"}),
        tool_call_id="t",
    )
    assert named is not None
    assert named.label == "x__y"
