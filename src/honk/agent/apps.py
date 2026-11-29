"""MCP Apps detection (#17).

Goose marks a tool result that has an interactive MCP App UI by putting
``_meta.goose.mcpApp = {resourceUri, extensionName, toolName}`` on the
``tool_call_update`` for that call, both live and when replaying a session via
``session/load``. Goose strips any ``goose.mcpApp`` an MCP server puts in its
own result metadata, so this field comes from Goose itself.

This is an unstable Goose extension, so parsing is defensive: anything malformed
is ignored rather than raised. This module only *reads* metadata; opening an app
needs the browser bridge (#18).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

UI_SCHEME = "ui://"


@dataclass(frozen=True, slots=True)
class McpApp:
    resource_uri: str
    extension_name: str
    tool_name: str
    tool_call_id: str
    title: str = ""

    @property
    def label(self) -> str:
        return self.title or self.tool_name or self.resource_uri


def _mapping(value: object) -> Mapping[str, object] | None:
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else None


def parse_mcp_app(meta: object, *, tool_call_id: str, title: str = "") -> McpApp | None:
    """Extract an :class:`McpApp` from a tool call's ``_meta``, or ``None``.

    Requires a ``ui://`` ``resourceUri`` and a non-empty ``extensionName`` (both are
    needed to fetch the app later). ``toolName`` is optional.
    """
    root = _mapping(meta)
    goose = _mapping(root.get("goose")) if root is not None else None
    app = _mapping(goose.get("mcpApp")) if goose is not None else None
    if app is None:
        return None
    uri = app.get("resourceUri")
    extension = app.get("extensionName")
    tool = app.get("toolName", "")
    if not isinstance(uri, str) or not uri.startswith(UI_SCHEME) or len(uri) <= len(UI_SCHEME):
        return None
    if not isinstance(extension, str) or not extension.strip():
        return None
    if not isinstance(tool, str):
        tool = ""
    return McpApp(
        resource_uri=uri,
        extension_name=extension,
        tool_name=tool,
        tool_call_id=tool_call_id,
        title=title,
    )
