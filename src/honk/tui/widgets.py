"""Transcript widgets."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar

from rich.syntax import Syntax
from rich.text import Text
from textual.actions import SkipAction
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Collapsible, Markdown, Static, TextArea

from honk.tui.pastes import PasteStore
from honk.tui.permission_detail import unified_diff

if TYPE_CHECKING:
    from acp.schema import (
        ContentToolCallContent,
        FileEditToolCallContent,
        PlanEntry,
        TerminalToolCallContent,
        ToolCallContentSession,
        ToolCallProgress,
        ToolCallStart,
    )
    from textual import events
    from textual.widgets.text_area import Edit, EditResult, Location

    from honk.agent.apps import McpApp

    type ToolContent = (
        ContentToolCallContent
        | FileEditToolCallContent
        | TerminalToolCallContent
        | ToolCallContentSession
    )

STATUS_ICON = {
    "pending": ("○", "dim"),
    "in_progress": ("◐", "yellow"),
    "completed": ("●", "green"),
    "failed": ("✗", "red"),
}
KIND_ICON = {
    "read": "📖",
    "edit": "✏️ ",
    "delete": "🗑 ",
    "move": "📦",
    "search": "🔎",
    "execute": "⚡",
    "think": "💭",
    "fetch": "🌐",
    "switch_mode": "🔀",
    "other": "🔧",
}
PLAN_ICON = {"pending": "☐", "in_progress": "◐", "completed": "☑"}
MAX_TOOL_TEXT = 4000
THOUGHT_FLUSH_SECONDS = 0.05


class UserMessage(Static):
    def __init__(self, text: str) -> None:
        super().__init__(Text(text), classes="user-message")


class SystemNotice(Static):
    def __init__(self, text: str | Text, *, severity: str = "info") -> None:
        super().__init__(
            text if isinstance(text, Text) else Text(text), classes=f"notice {severity}"
        )


class AgentMessage(Markdown):
    """Streaming markdown with coalesced rendering.

    Chunks are buffered and rendered by a single background loop that appends
    everything that accumulated while the previous render was in flight, so the
    number of renders tracks the screen, not the chunk rate. Appending per chunk
    re-parses and rebuilds blocks for every token and froze the UI for seconds on
    long replies.

    We deliberately don't use Textual's ``MarkdownStream``: its ``stop()`` cancels
    the render task, and a render that is in flight at that moment keeps running
    detached while the final flush starts a second, overlapping ``append`` -- so
    ``stop()`` can return before the text is complete. Here appends are strictly
    sequential and :meth:`finish` simply waits for the loop to drain.
    """

    def __init__(self) -> None:
        super().__init__("", classes="agent-message")
        self.raw = ""
        self._pending: list[str] = []
        self._renderer: asyncio.Task[None] | None = None

    async def add_chunk(self, text: str) -> None:
        if not text:
            return
        self.raw += text
        self._pending.append(text)
        if self._renderer is None or self._renderer.done():
            self._renderer = asyncio.create_task(self._render_pending())

    async def _render_pending(self) -> None:
        while self._pending and self.is_attached:
            batch = "".join(self._pending)
            self._pending.clear()
            await self.append(batch)

    async def finish(self) -> None:
        """Wait until every chunk received so far has been rendered."""
        if self._renderer is not None:
            await self._renderer
            self._renderer = None


class ThoughtBlock(Collapsible):
    def __init__(self, *, collapsed: bool = True) -> None:
        self._body = Static("", classes="thought-body")
        self.raw = ""
        self._flush_pending = False
        super().__init__(self._body, title="thinking…", collapsed=collapsed, classes="thought")

    def add_chunk(self, text: str) -> None:
        self.raw += text
        # Re-render at most every THOUGHT_FLUSH_SECONDS, however many chunks arrive.
        # (A timer, not call_after_refresh: that waits for some *other* repaint and can
        # leave the block stale when nothing else on screen changes.)
        if not self._flush_pending:
            self._flush_pending = True
            self.set_timer(THOUGHT_FLUSH_SECONDS, self._flush)

    def _flush(self) -> None:
        self._flush_pending = False
        self._body.update(Text(self.raw, style="italic dim"))
        first = self.raw.strip().splitlines()[0] if self.raw.strip() else "thinking…"
        self.title = f"💭 {first[:80]}"


def render_diff(path: str, old: str | None, new: str) -> Text:
    """A highlighted diff, as ``Text``: Textual can't select inside other renderables."""
    diff = unified_diff(path, old, new)
    if len(diff) > MAX_TOOL_TEXT:
        diff = diff[:MAX_TOOL_TEXT] + "\n… (diff truncated)\n"
    text = Syntax("", "diff", theme="ansi_dark").highlight(diff or "(no changes)")
    text.rstrip()
    return text


def _content_text(block: Any) -> str:
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return text
    uri = getattr(block, "uri", None)
    if isinstance(uri, str):
        return f"[{getattr(block, 'name', uri)}]({uri})"
    resource = getattr(block, "resource", None)
    if resource is not None:
        return str(getattr(resource, "text", "") or getattr(resource, "uri", ""))
    return f"<{getattr(block, 'type', 'content')}>"


class ToolCallWidget(Vertical):
    """One tool call, updated in place as ``tool_call_update`` notifications arrive."""

    status: reactive[str] = reactive("pending")

    def __init__(self, start: ToolCallStart) -> None:
        super().__init__(classes="tool-call")
        self.tool_call_id = start.tool_call_id
        self.title_text = start.title
        self.kind = start.kind or "other"
        self.locations: list[tuple[str, int | None]] = []
        self.terminal_ids: list[str] = []
        self.raw_input: Any = start.raw_input
        self.mcp_app: McpApp | None = None
        # (not `app`: that's Textual's Widget.app)
        self._header = Static(classes="tool-header")
        self._body = Static(classes="tool-body")
        self._app_line = Static(classes="tool-app")
        self._contents: list[ToolContent] = list(start.content or [])
        self._set_locations(start.locations)
        self.set_reactive(ToolCallWidget.status, start.status or "pending")

    def compose(self):  # noqa: ANN201
        yield self._header
        yield self._body
        yield self._app_line

    def on_mount(self) -> None:
        self._refresh()

    def _set_locations(self, locations: Any) -> None:
        if locations:
            self.locations = [(loc.path, loc.line) for loc in locations]

    def apply(self, update: ToolCallProgress) -> None:
        if update.title:
            self.title_text = update.title
        if update.kind:
            self.kind = update.kind
        if update.content is not None:
            self._contents = list(update.content)
        if update.raw_input is not None:
            self.raw_input = update.raw_input
        self._set_locations(update.locations)
        if update.status:
            self.status = update.status
        self._refresh()

    def watch_status(self) -> None:
        self._refresh()

    def _refresh(self) -> None:
        if not self.is_mounted:
            return
        icon, style = STATUS_ICON.get(self.status, ("?", ""))
        header = Text.assemble(
            (f"{icon} ", style),
            (KIND_ICON.get(self.kind, "🔧") + " ", ""),
            (self.title_text, "bold"),
        )
        if self.locations:
            path, line = self.locations[0]
            header.append(f"  {path}{f':{line}' if line else ''}", style="dim")
        self._header.update(header)
        self.set_class(self.status == "failed", "failed")

        parts: list[Text] = []
        for item in self._contents:
            match item.type:
                case "diff":
                    parts.append(render_diff(item.path, item.old_text, item.new_text))
                case "terminal":
                    self.terminal_ids.append(item.terminal_id)
                    parts.append(Text(f"[terminal {item.terminal_id}]", style="dim"))
                case "session":
                    parts.append(Text(f"[session {item.session_id}]", style="dim"))
                case "content":  # no catch-all, so pyright reports types a new SDK adds
                    text = _content_text(item.content)
                    if len(text) > MAX_TOOL_TEXT:
                        text = text[:MAX_TOOL_TEXT] + "\n… (truncated)"
                    parts.append(Text(text, style="dim"))
        if not parts and self.raw_input and self.status in ("pending", "in_progress"):
            try:
                preview = json.dumps(self.raw_input, indent=None, default=str)
            except TypeError:
                preview = str(self.raw_input)
            parts.append(Text(preview[:300], style="dim italic"))
        self._body.update(Text("\n").join(parts))
        self._body.display = bool(parts)
        if self.mcp_app is not None:
            self._app_line.update(
                Text(f"🧩 interactive app available: {self.mcp_app.label} (/app)")
            )
        self._app_line.display = self.mcp_app is not None

    def set_mcp_app(self, app: McpApp) -> None:
        self.mcp_app = app
        self._refresh()


class PlanWidget(Static):
    def __init__(self) -> None:
        super().__init__(classes="plan")

    def set_entries(self, entries: list[PlanEntry]) -> None:
        text = Text("Plan\n", style="bold")
        for e in entries:
            style = {"completed": "dim strike", "in_progress": "bold yellow"}.get(e.status, "")
            text.append(f"  {PLAN_ICON.get(e.status, '☐')} {e.content}\n", style=style)
        self.update(text)


class PromptInput(TextArea):
    """Multi-line input.

    Enter submits; Shift+Enter, Alt+Enter or Ctrl+J insert a newline (Shift+Enter
    only where the terminal reports it distinctly). Ctrl+D on an empty prompt asks
    to quit; otherwise it deletes forward as usual.

    A large paste goes in as a placeholder (:mod:`honk.tui.pastes`) that edits as a unit:
    deleting any of it removes it all, and nothing can be typed inside it.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "submit", "Send", show=True, priority=True),
        Binding("shift+enter,alt+enter,ctrl+j", "newline", "Newline", show=False, priority=True),
        Binding("ctrl+d", "ctrl_d", "Quit (empty prompt)", show=False, priority=True),
        Binding("up", "history_prev", show=False),
        Binding("down", "history_next", show=False),
    ]

    class Submitted(Message):
        def __init__(self, value: str, display: str) -> None:
            super().__init__()
            self.value = value
            """The full prompt, pastes expanded."""
            self.display = display
            """The prompt as typed, large pastes still placeholders."""

    class TextSelected(Message):
        """The user finished selecting *text* in the prompt with the mouse."""

        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    class QuitRequested(Message):
        """Ctrl+D on an empty prompt."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(soft_wrap=True, show_line_numbers=False, tab_behavior="focus", **kwargs)
        self.prompt_history: list[str] = []
        self._hist_idx: int | None = None
        self._pastes = PasteStore()

    @property
    def expanded_text(self) -> str:
        """The text that would be sent: ``text`` with large pastes put back."""
        return self._pastes.expand(self.text)

    # ------------------------------------------------------------- copy / paste
    async def _on_paste(self, event: events.Paste) -> None:
        event.prevent_default()  # TextArea's handler would insert the raw text too
        event.stop()
        self._insert_paste(event.text)

    def action_paste(self) -> None:
        self._insert_paste(self.app.clipboard)

    def _insert_paste(self, text: str) -> None:
        self.replace(self._pastes.collapse(text), *self.selection, maintain_selection_offset=False)

    def action_copy(self) -> None:
        if not self.selected_text:
            raise SkipAction
        self.app.copy_to_clipboard(self._pastes.expand(self.selected_text))

    def action_cut(self) -> None:
        super().action_cut()
        cut = self.app.clipboard
        if (full := self._pastes.expand(cut)) != cut:
            self.app.copy_to_clipboard(full)

    def on_mouse_up(self) -> None:
        if self.selected_text:
            self.post_message(self.TextSelected(self._pastes.expand(self.selected_text)))

    def edit(self, edit: Edit) -> EditResult:
        """Every edit comes through here: widen it to cover whole placeholders."""
        start, end = sorted((edit.from_location, edit.to_location))
        if start == end:
            new_start = new_end = self._outside_paste(start, after=True)
        else:
            new_start = self._outside_paste(start, after=False)
            new_end = self._outside_paste(end, after=True)
        if (new_start, new_end) != (start, end):
            edit = replace(
                edit,
                from_location=new_start,
                to_location=new_end,
                maintain_selection_offset=False,
            )
        return super().edit(edit)

    def _outside_paste(self, location: Location, *, after: bool) -> Location:
        row, column = location
        for start, end in self._pastes.spans(self.document.get_line(row)):
            if start < column < end:
                return row, end if after else start
        return location

    # ----------------------------------------------------------------- actions
    def action_submit(self) -> None:
        display = self.text.strip()
        if not display:
            return
        self.prompt_history.append(display)
        self._hist_idx = None
        self.clear()
        self.post_message(self.Submitted(self._pastes.expand(display), display))

    def action_newline(self) -> None:
        self.insert("\n")

    def action_ctrl_d(self) -> None:
        if self.text:
            self.action_delete_right()
        else:
            self.post_message(self.QuitRequested())

    def action_history_prev(self) -> None:
        if self.cursor_location[0] != 0 or not self.prompt_history:
            self.action_cursor_up()
            return
        self._hist_idx = (
            len(self.prompt_history) - 1 if self._hist_idx is None else max(0, self._hist_idx - 1)
        )
        self.text = self.prompt_history[self._hist_idx]
        self.move_cursor(self.document.end)

    def action_history_next(self) -> None:
        last_line = self.document.line_count - 1
        if self._hist_idx is None or self.cursor_location[0] != last_line:
            self.action_cursor_down()
            return
        self._hist_idx += 1
        if self._hist_idx >= len(self.prompt_history):
            self._hist_idx = None
            self.text = ""
        else:
            self.text = self.prompt_history[self._hist_idx]
        self.move_cursor(self.document.end)
