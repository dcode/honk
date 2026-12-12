"""Modal screens."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, cast

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, OptionList, Static
from textual.widgets.option_list import Option

from honk.tui.permission_detail import build_detail

if TYPE_CHECKING:
    from acp.schema import PermissionOption, ToolCallUpdate
    from textual import events
    from textual.app import ComposeResult

    from honk.agent.prompt import Mention

# Rows the dialog needs besides the detail pane: heading (+margin), the "more"
# line, buttons (+margin), padding and border, plus a little screen margin.
DIALOG_CHROME_ROWS = 16
WARNING_ROWS = 3  # a forced-confirmation warning wraps to about two lines plus a margin
MIN_DETAIL_ROWS = 3

OPTION_VARIANT = {
    "allow_once": "primary",
    "allow_always": "success",
    "reject_once": "warning",
    "reject_always": "error",
}


class DetailScroll(VerticalScroll):
    """The permission detail pane. Not focusable: Tab/arrows stay on the options."""

    can_focus = False


class PermissionScreen(ModalScreen[str | None]):
    """Ask the user to pick one of the agent's permission options. Esc = cancel.

    Shows everything being approved, un-truncated, with the exact input above the
    agent's own description (#6). ↑/↓/PgUp/PgDn/Home/End scroll the detail;
    1-9 pick an option; ←/→/Tab move between options; Enter presses one.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss_none", "Cancel"),
        Binding("up", "scroll_detail('up')", "Scroll up", show=False, priority=True),
        Binding("down", "scroll_detail('down')", "Scroll down", show=False, priority=True),
        Binding("pageup", "scroll_detail('page_up')", show=False, priority=True),
        Binding("pagedown", "scroll_detail('page_down')", show=False, priority=True),
        Binding("home", "scroll_detail('home')", show=False, priority=True),
        Binding("end", "scroll_detail('end')", show=False, priority=True),
        Binding("left", "app.focus_previous", show=False),
        Binding("right", "app.focus_next", show=False),
    ]

    def __init__(
        self,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        *,
        cwd: Path | None = None,
        always_note: str | None = None,
        warning: str | None = None,
    ) -> None:
        super().__init__(classes="permission-screen")
        self.tool_call = tool_call
        self.options = options
        self.always_note = always_note
        self.warning = warning
        self.detail = build_detail(tool_call, cwd or Path.cwd())

    @property
    def detail_text(self) -> str:
        """Plain text of the detail pane, exactly as rendered (for tests and logs)."""
        return self.detail.plain

    def compose(self) -> ComposeResult:
        with Vertical(id="permission-dialog"):
            yield Static("The agent asks for permission", id="permission-heading")
            if self.warning:  # forced confirmations, e.g. Dangerous Variables (#12)
                yield Static(self.warning, id="permission-warning")
            with DetailScroll(id="permission-detail"):
                yield Static(self.detail, id="permission-body")
            yield Static("", id="permission-more")
            if self.always_note:
                yield Static(self.always_note, id="permission-always")
            with Horizontal(id="permission-buttons"):
                for i, opt in enumerate(self.options, start=1):
                    label = f"{i}. {opt.name}"
                    if opt.kind == "allow_always" and self.tool_call.kind == "execute":
                        label += " ⚠ any command, this Turn"
                    yield Button(
                        label,
                        id=f"opt-{i}",
                        variant=OPTION_VARIANT.get(opt.kind, "default"),  # type: ignore[arg-type]
                    )

    @property
    def scroller(self) -> DetailScroll:
        return self.query_one("#permission-detail", DetailScroll)

    def on_mount(self) -> None:
        if self.options:
            self.query_one("#opt-1", Button).focus()
        self.watch(self.scroller, "scroll_y", self._update_more, init=False)
        self._fit_detail()

    def on_resize(self, _: events.Resize) -> None:
        self._fit_detail()

    def _fit_detail(self) -> None:
        """Cap the detail pane so the options are always on screen, however long it is."""
        chrome = DIALOG_CHROME_ROWS + (WARNING_ROWS if self.warning else 0)
        rows = max(MIN_DETAIL_ROWS, self.size.height - chrome)
        self.scroller.styles.max_height = rows
        self.call_after_refresh(self._update_more)

    @property
    def lines_below(self) -> int:
        scroller = self.scroller
        return max(0, round(scroller.max_scroll_y - scroller.scroll_y))

    def _update_more(self) -> None:
        more = self.query_one("#permission-more", Static)
        remaining = self.lines_below
        more.update(f"↓ {remaining} more line{'s' if remaining != 1 else ''}" if remaining else "")
        more.display = remaining > 0

    def action_scroll_detail(self, where: str) -> None:
        scroller = self.scroller
        match where:
            case "up":
                scroller.scroll_up(animate=False)
            case "down":
                scroller.scroll_down(animate=False)
            case "page_up":
                scroller.scroll_page_up(animate=False)
            case "page_down":
                scroller.scroll_page_down(animate=False)
            case "home":
                scroller.scroll_home(animate=False)
            case _:
                scroller.scroll_end(animate=False)
        self.call_after_refresh(self._update_more)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        idx = int((event.button.id or "opt-0").removeprefix("opt-")) - 1
        self.dismiss(self.options[idx].option_id if 0 <= idx < len(self.options) else None)

    def on_key(self, event: events.Key) -> None:
        if event.key.isdigit():
            idx = int(event.key) - 1
            if 0 <= idx < len(self.options):
                event.stop()
                self.dismiss(self.options[idx].option_id)

    def action_dismiss_none(self) -> None:
        self.dismiss(None)


@dataclass(frozen=True, slots=True)
class ModelChoice:
    value: str
    name: str
    description: str | None = None


def model_choices(option: object) -> list[ModelChoice]:
    """Flatten an ACP select config option (plain or grouped) into choices."""
    out: list[ModelChoice] = []
    items: list[object] = list(getattr(option, "options", None) or [])
    for item in items:
        nested: object = getattr(item, "options", None)
        group: list[object] = cast("list[object]", nested) if isinstance(nested, list) else [item]
        for choice in group:
            value: object = getattr(choice, "value", None)
            if isinstance(value, str):
                name: object = getattr(choice, "name", None) or value
                desc: object = getattr(choice, "description", None)
                out.append(ModelChoice(value, str(name), desc if isinstance(desc, str) else None))
    return out


class ModelPickerScreen(ModalScreen[str | None]):
    """Pick the agent's model without touching the prompt being typed (#25).

    Type to filter, Enter or click to choose, Esc to cancel.
    """

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss_none", "Cancel")]

    def __init__(
        self,
        choices: list[ModelChoice],
        current: str | None,
        notes: dict[str, str] | None = None,
    ) -> None:
        super().__init__(classes="model-picker-screen")
        self.choices = choices
        self.current = current
        self.notes = notes or {}
        """Extra per-model detail, e.g. credit weights from the proxy (#24)."""

    def compose(self) -> ComposeResult:
        with Vertical(id="model-dialog"):
            yield Static("Switch model", id="model-heading")
            yield Input(placeholder="type to filter…", id="model-filter")
            yield OptionList(id="model-list")

    def on_mount(self) -> None:
        self._populate("")
        self.query_one("#model-filter", Input).focus()

    def _populate(self, query: str) -> None:
        options = self.query_one("#model-list", OptionList)
        options.clear_options()
        q = query.casefold()
        highlight = 0
        for choice in self.choices:
            haystack = f"{choice.value} {choice.name} {choice.description or ''}".casefold()
            if q and q not in haystack:
                continue
            marker = "● " if choice.value == self.current else "  "
            label = f"{marker}{choice.name}"
            if choice.name != choice.value:
                label += f"  ({choice.value})"
            if choice.description:
                label += f" — {choice.description}"
            if note := self.notes.get(choice.value):
                label += f"  [{note}]"
            if choice.value == self.current:
                highlight = options.option_count
            options.add_option(Option(label, id=choice.value))
        if options.option_count:
            options.highlighted = highlight

    def on_input_changed(self, event: Input.Changed) -> None:
        self._populate(event.value)

    def on_input_submitted(self, _: Input.Submitted) -> None:
        options = self.query_one("#model-list", OptionList)
        if options.highlighted is not None and options.option_count:
            self.dismiss(options.get_option_at_index(options.highlighted).id)

    def on_key(self, event: events.Key) -> None:
        # Arrow keys move through the list while typing in the filter box.
        if event.key in ("up", "down"):
            options = self.query_one("#model-list", OptionList)
            if event.key == "up":
                options.action_cursor_up()
            else:
                options.action_cursor_down()
            event.stop()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_dismiss_none(self) -> None:
        self.dismiss(None)


@dataclass(frozen=True, slots=True)
class QuitDecision:
    quit: bool
    dont_ask_again: bool = False


class QuitScreen(ModalScreen[QuitDecision]):
    """Confirm quitting (Ctrl+D on an empty prompt, #25). Y/Enter quit, N/Esc stay."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,n", "stay", "Stay"),
        Binding("y", "quit_now", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="quit-dialog"):
            yield Static("Quit honk?", id="quit-heading")
            yield Checkbox("Don't ask again", id="quit-dont-ask")
            with Horizontal(id="quit-buttons"):
                yield Button("Quit", id="quit-yes", variant="error")
                yield Button("Stay", id="quit-no")

    def on_mount(self) -> None:
        self.query_one("#quit-yes", Button).focus()

    def _decision(self, *, quit_now: bool) -> QuitDecision:
        return QuitDecision(quit_now, self.query_one("#quit-dont-ask", Checkbox).value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._decision(quit_now=event.button.id == "quit-yes"))

    def action_quit_now(self) -> None:
        self.dismiss(self._decision(quit_now=True))

    def action_stay(self) -> None:
        self.dismiss(QuitDecision(quit=False))


type AttachChoice = Literal["embed", "link"]


def display_path(path: Path, cwd: Path) -> str:
    """Workspace-relative, else ``~``-relative, else absolute."""
    for base, prefix in ((cwd, None), (Path.home(), Path("~"))):
        try:
            rel = path.relative_to(base)
        except ValueError:
            continue
        return str(rel if prefix is None else prefix / rel)  # OS separators throughout
    return str(path)


class AttachmentScreen(ModalScreen[AttachChoice | None]):
    """Confirm @mentions outside the workspace or on sensitive paths (#14).

    Embed reads and sends the files; Link only sends a ``resource_link`` without
    reading them; Cancel (Esc) aborts the submission and keeps the draft. Cancel has
    focus so a stray Enter never embeds anything.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,c,3", "choose('cancel')", "Cancel"),
        Binding("e,1", "choose('embed')", "Embed"),
        Binding("l,2", "choose('link')", "Link only"),
        Binding("left", "app.focus_previous", show=False),
        Binding("right", "app.focus_next", show=False),
    ]

    def __init__(self, flagged: list[Mention], cwd: Path, *, can_embed: bool = True) -> None:
        super().__init__(classes="attachment-screen")
        self.flagged = flagged
        self.cwd = cwd
        self.can_embed = can_embed

    @property
    def detail_text(self) -> str:
        return self._detail().plain

    def _detail(self) -> Text:
        text = Text()
        for m in self.flagged:
            text.append("⚠ ", style="bold yellow")
            text.append(f"@{m.raw}", style="bold")
            # Say where it really points unless the user typed exactly that path (a
            # relative path, "~" or a symlink gets the arrow; a full real path doesn't).
            if Path(m.raw).expanduser() != m.path:
                text.append(f"  → {display_path(m.path, self.cwd)}")
            text.append(f"\n    {m.reason}\n", style="yellow")
        if not self.can_embed:
            text.append("\nThe agent doesn't accept embedded files: Embed sends a link too.\n")
        return text

    def compose(self) -> ComposeResult:
        with Vertical(id="attach-dialog"):
            yield Static("Attach these files?", id="attach-heading")
            with VerticalScroll(id="attach-detail"):
                yield Static(self._detail(), id="attach-body")
            with Horizontal(id="attach-buttons"):
                yield Button("1. Embed", id="attach-embed", variant="warning")
                yield Button("2. Link only", id="attach-link", variant="primary")
                yield Button("3. Cancel", id="attach-cancel")

    def on_mount(self) -> None:
        self.query_one("#attach-cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.action_choose((event.button.id or "").removeprefix("attach-"))

    def action_choose(self, choice: str) -> None:
        match choice:
            case "embed" | "link":
                self.dismiss(choice)
            case _:
                self.dismiss(None)
