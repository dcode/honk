"""Modal screens."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

if TYPE_CHECKING:
    from acp.schema import PermissionOption, ToolCallUpdate
    from textual.app import ComposeResult

OPTION_VARIANT = {
    "allow_once": "primary",
    "allow_always": "success",
    "reject_once": "warning",
    "reject_always": "error",
}


class PermissionScreen(ModalScreen[str | None]):
    """Ask the user to pick one of the agent's permission options. Esc = cancel."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss_none", "Cancel")]

    def __init__(self, tool_call: ToolCallUpdate, options: list[PermissionOption]) -> None:
        super().__init__(classes="permission-screen")
        self.tool_call = tool_call
        self.options = options

    def compose(self) -> ComposeResult:
        tc = self.tool_call
        title = tc.title or tc.name or tc.tool_call_id
        detail = Text()
        detail.append("The agent wants to run:\n", style="dim")
        detail.append(f"{title}\n", style="bold")
        if tc.kind:
            detail.append(f"kind: {tc.kind}\n", style="dim")
        for loc in tc.locations or []:
            detail.append(f"  {loc.path}{f':{loc.line}' if loc.line else ''}\n", style="cyan")
        if tc.raw_input is not None:
            try:
                raw = json.dumps(tc.raw_input, indent=2, default=str)
            except TypeError:
                raw = str(tc.raw_input)
            detail.append(raw[:1500], style="dim")
        with Vertical(id="permission-dialog"):
            yield Static(detail, id="permission-detail")
            with Horizontal(id="permission-buttons"):
                for i, opt in enumerate(self.options, start=1):
                    yield Button(
                        f"{i}. {opt.name}",
                        id=f"opt-{i}",
                        variant=OPTION_VARIANT.get(opt.kind, "default"),  # type: ignore[arg-type]
                    )

    def on_mount(self) -> None:
        if self.options:
            self.query_one("#opt-1", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        idx = int((event.button.id or "opt-0").removeprefix("opt-")) - 1
        self.dismiss(self.options[idx].option_id if 0 <= idx < len(self.options) else None)

    def on_key(self, event: object) -> None:
        key = getattr(event, "key", "")
        if isinstance(key, str) and key.isdigit():
            idx = int(key) - 1
            if 0 <= idx < len(self.options):
                self.dismiss(self.options[idx].option_id)

    def action_dismiss_none(self) -> None:
        self.dismiss(None)
