"""The Textual application."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.widgets import Footer, Static, TextArea

from honk import prefs
from honk.agent.apps import parse_mcp_app
from honk.agent.client import PermissionDecision
from honk.agent.options import choices as option_choices
from honk.agent.options import find_option
from honk.agent.prompt import Mention, PromptParts, build_prompt, parse_mentions
from honk.agent.session import AgentSession, AgentStartError, ProviderWaitError
from honk.clipboard import copy_with_helpers, helper_routes
from honk.ide import EditorSnapshot, collect_context, open_in_editor
from honk.proxy.client import fetch_usage, model_notes, status_line
from honk.proxy.limiter import fmt_wait
from honk.tui.commands import CommandRouter
from honk.tui.resume import Startup
from honk.tui.screens import (
    PICK_PROVIDER,
    AttachChoice,
    AttachmentScreen,
    ModelPickerScreen,
    PermissionScreen,
    QuitDecision,
    QuitScreen,
)
from honk.tui.terminal_input import SGR_MOUSE
from honk.tui.widgets import (
    AgentMessage,
    PlanWidget,
    PromptInput,
    SystemNotice,
    ThoughtBlock,
    ToolCallWidget,
    UserMessage,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from acp.schema import AvailableCommand, PermissionOption, ToolCallUpdate
    from textual.screen import Screen
    from textual.selection import Selection
    from textual.widget import Widget

    from honk.agent.apps import McpApp
    from honk.agent.client import ClientEvents, SessionUpdate
    from honk.agent.options import Choice
    from honk.agent.session import ConfigOption
    from honk.config import Config
    from honk.environment import TerminalEnv

    type SessionFactory = Callable[[Config, Path, ClientEvents], AgentSession]

SKIP_QUIT_CONFIRM = "skip_quit_confirm"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
CONTEXT_REFRESH_SECONDS = 5.0
PROXY_REFRESH_SECONDS = 15.0


def short_path(path: Path) -> str:
    try:
        return str(Path("~") / path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def fmt_tokens(n: int) -> str:
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


class HonkApp(App[None]):
    CSS_PATH = "app.tcss"
    TITLE = "honk"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "interrupt", "Cancel turn", show=True),
        Binding("ctrl+c", "ctrl_c", "Cancel/Quit", show=False, priority=True),
        Binding("ctrl+l", "clear_transcript", "Clear", show=True),
        Binding("ctrl+t", "toggle_thoughts", "Thoughts", show=True),
        Binding("ctrl+o", "pick_model", "Model", show=True),
    ]

    def __init__(
        self,
        config: Config,
        cwd: Path,
        term: TerminalEnv,
        *,
        session_factory: SessionFactory | None = None,
        startup: Startup | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.startup = startup or Startup()
        """New session, or which one to resume, plus model/provider (#33)."""
        self.cwd = cwd.resolve()
        self.term = term
        factory = session_factory or AgentSession
        self.session = factory(config, self.cwd, self)
        self.commands = CommandRouter(self)
        self.available_commands: list[AvailableCommand] = []
        self.apps: list[McpApp] = []
        """MCP Apps seen on tool results this session, in order (#17)."""
        self.snapshot: EditorSnapshot | None = None
        self.mention_preview: list[Mention] = []
        """``@mentions`` in the prompt being typed, shown in the context bar (#14)."""
        self.busy = False
        self.ready = False
        self.usage: tuple[int, int] | None = None
        self.proxy_usage: dict[str, Any] | None = None
        """Last ``/__honk/usage`` snapshot when ``[proxy] enabled`` (#24)."""
        self.session_title: str | None = None
        self.show_thoughts = config.ui.show_thoughts
        self._message: AgentMessage | None = None
        self._thought: ThoughtBlock | None = None
        self._plan: PlanWidget | None = None
        self._tools: dict[str, ToolCallWidget] = {}
        self._spin_idx = 0
        self._last_ctrl_c = 0.0
        self._copied_selection: dict[Widget, Selection] | None = None
        self._clipboard_routes = helper_routes(term)
        self._shut_down = False
        self._pending_commands = 0
        self._command_lock = asyncio.Lock()
        if config.ui.theme:
            self.theme = config.ui.theme

    # ================================================================ layout
    def compose(self) -> ComposeResult:
        yield Static(id="status-bar")
        yield VerticalScroll(id="transcript")
        yield Static(id="spinner")
        yield Static(id="context-bar")
        yield PromptInput(id="prompt")
        yield Footer()

    @property
    def transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    async def on_mount(self) -> None:
        self.query_one("#spinner", Static).display = False
        self.query_one(PromptInput).focus()
        # Stick to the bottom as content grows; released while the user scrolls up
        # and re-engaged when they return to the bottom.
        self.transcript.anchor()
        self.refresh_status()
        self.set_interval(0.1, self._tick_spinner)
        self.boot()
        if self.config.ide.mode != "off":
            self.set_interval(CONTEXT_REFRESH_SECONDS, self.refresh_context)
            self.refresh_context()
        if self.config.proxy.enabled:
            self.set_interval(PROXY_REFRESH_SECONDS, self.refresh_proxy)
            self.refresh_proxy()

    async def mount_entry(self, widget: Widget) -> None:
        await self.transcript.mount(widget)

    async def notice(self, text: str | Text, severity: str = "info") -> None:
        await self.mount_entry(SystemNotice(text, severity=severity))

    # ================================================================ status
    def refresh_status(self) -> None:
        parts: list[str] = ["🪿 " + (self.session.agent_name if self.ready else "starting…")]
        if self.session.modes is not None:
            parts.append(f"mode: {self.session.modes.current_mode_id}")
        if (model := self.model_option()) is not None:
            provider = self.session.option_value("provider")
            parts.append(f"model: {model.current_value}" + (f" ({provider})" if provider else ""))
        parts.append(short_path(self.cwd))
        if badges := self.term.badges():
            parts.append("[" + ", ".join(badges) + "]")
        policy = self.session.client.policy
        if self.config.permissions.yolo or policy.yolo:
            parts.append("⚠ yolo")
        if grants := list(policy.grants):
            names = ", ".join(g.name for g in grants[:2]) + ("…" if len(grants) > 2 else "")
            parts.append(f"🔓 {len(grants)} grant{'s' if len(grants) != 1 else ''}: {names}")
        if self.usage:
            used, size = self.usage
            parts.append(f"ctx {fmt_tokens(used)}/{fmt_tokens(size)}")
        if self.config.proxy.enabled:
            parts.append(status_line(self.proxy_usage))
        if self.session_title:
            parts.append(self.session_title)
        if found := self.query("#status-bar"):  # absent during teardown
            found.first(Static).update(" · ".join(parts))

    def _render_context_bar(self) -> None:
        if not (found := self.query("#context-bar")):
            return
        bar = found.first(Static)
        snap = self.snapshot
        text = Text()
        for m in self.mention_preview:
            if m.flagged:
                text.append(f"⚠ @{m.raw} ({m.reason})", style="bold yellow")
            else:
                text.append(f"📎 @{m.raw}", style="bold")
            text.append("  ")
        if snap is None or snap.is_empty():
            if not text:
                text.append("@file to attach · /help for commands", style="dim")
            bar.update(text)
            return
        if text:
            text.append("│ ", style="dim")
        if (active := snap.active) is not None:
            try:
                rel = active.relative_to(self.cwd)
            except ValueError:
                rel = active
            attach = "📎 " if self.config.ide.attach_active_editor else ""
            text.append(f"{attach}{rel}", style="bold")
            if len(snap.editors) > 1:
                text.append(f"  +{len(snap.editors) - 1} open", style="dim")
        if snap.modified:
            text.append(f"  ✎ {len(snap.modified)} modified", style="dim")
        text.append(f"  ({snap.source})", style="dim")
        bar.update(text)

    @work(exclusive=True, group="context")
    async def refresh_context(self) -> None:
        self.snapshot = await collect_context(self.cwd, self.config.ide, self.term)
        self._render_context_bar()

    @work(exclusive=True, group="proxy")
    async def refresh_proxy(self) -> None:
        self.proxy_usage = await fetch_usage(self.config.proxy.base_url)
        self.refresh_status()

    def _tick_spinner(self) -> None:
        if self._shut_down or not (found := self.query("#spinner")):
            return  # timer can fire during teardown
        spinner = found.first(Static)
        waiting = self.busy or self._pending_commands > 0
        spinner.display = waiting
        if waiting:
            self._spin_idx = (self._spin_idx + 1) % len(SPINNER)
            label = "working…  (esc to cancel)" if self.busy else "waiting for agent…"
            spinner.update(f"{SPINNER[self._spin_idx]} {label}")

    # ================================================================ boot
    @work(exclusive=True, group="agent")
    async def boot(self) -> None:
        try:
            await self.session.start()
        except (AgentStartError, OSError) as exc:
            await self.notice(f"Could not start agent: {exc}", "error")
            await self.notice(f"agent stderr log: {self.session.stderr_log}", "info")
            return
        except Exception as exc:
            await self.notice(f"Agent handshake failed: {exc!r}", "error")
            return
        await self.notice(
            Text.assemble(
                ("Connected to ", "dim"),
                (self.session.agent_name, "bold"),
                (f" in {short_path(self.cwd)}. ", "dim"),
                ("/help", "bold"),
                (" for commands, ", "dim"),
                ("@path", "bold"),
                (" to attach files.", "dim"),
            )
        )
        for note in self.term.notes:
            await self.notice(note, "info")
        try:
            async with self._command_lock:  # before any command typed meanwhile
                await self.commands.start(self.startup)
        except Exception as exc:
            await self.notice(f"Starting the session failed: {exc!r}", "error")
            return
        self.ready = True
        self.refresh_status()

    # ================================================================ input
    @property
    def yolo(self) -> bool:
        return self.session.client.policy.yolo

    def parse_mentions(self, text: str) -> PromptParts:
        return parse_mentions(text, self.cwd, self.session.client.paths)

    @on(TextArea.Changed, "#prompt")
    def preview_mentions(self) -> None:
        """Show what will be attached before it is sent (#14)."""
        text = self.query_one(PromptInput).expanded_text  # pasted @mentions attach too
        mentions = self.parse_mentions(text).mentions if "@" in text else []
        if mentions != self.mention_preview:
            self.mention_preview = mentions
            self._render_context_bar()

    @on(PromptInput.Submitted)
    async def handle_submit(self, event: PromptInput.Submitted) -> None:
        value = event.value
        # Decided on what was typed: a large paste that starts with "/" isn't a command.
        if self.commands.handles(event.display):
            # Commands may wait on the agent (session/new can take seconds while goose
            # starts extensions). Never await that here: this handler runs on the app's
            # message queue, which also delivers keystrokes, so the UI would freeze.
            self.run_command(value)
            return
        if not self.ready:
            await self.notice("Agent is not connected yet.", "warning")
            return
        if self.busy:
            await self.notice("Agent is busy — press Esc to cancel the current turn.", "warning")
            return
        parts = self.parse_mentions(value)
        if not parts.flagged or self.yolo:
            self.run_prompt(value, parts, embed_flagged=True, display=event.display)
            return

        def _decided(choice: AttachChoice | None) -> None:
            if choice is None:
                self.restore_draft(event.display)
                return
            self.run_prompt(value, parts, embed_flagged=choice == "embed", display=event.display)

        self.bell()
        can_embed = bool(self.session.prompt_capabilities.embedded_context)
        await self.push_screen(
            AttachmentScreen(parts.flagged, self.cwd, can_embed=can_embed), callback=_decided
        )

    def restore_draft(self, text: str) -> None:
        """Put a cancelled prompt back in the input, unless the user started another."""
        prompt = self.query_one(PromptInput)
        if not prompt.text:
            prompt.text = text
            prompt.move_cursor(prompt.document.end)
        prompt.focus()
        self.notify("Not sent: the prompt is back in the input.", timeout=3)

    @work(group="command")
    async def run_command(self, line: str, then: Callable[[], None] | None = None) -> None:
        """Run a slash command in order with the others; then call *then*, if given."""
        self._pending_commands += 1
        try:
            async with self._command_lock:  # run in submission order, one at a time
                await self.commands.dispatch(line)
            if then is not None:
                then()
        except Exception as exc:
            await self.notice(f"/{line[1:].split(' ', maxsplit=1)[0]} failed: {exc}", "error")
        finally:
            self._pending_commands -= 1

    @work(exclusive=True, group="prompt")
    async def run_prompt(
        self, text: str, parts: PromptParts, *, embed_flagged: bool, display: str
    ) -> None:
        """Send *text*; the transcript shows *display* (large pastes as placeholders)."""
        snapshot = self.snapshot if self.config.ide.mode != "off" else None
        blocks, parts = build_prompt(
            text,
            self.cwd,
            self.session.prompt_capabilities,
            snapshot=snapshot,
            attach_active=self.config.ide.attach_active_editor,
            parts=parts,
            embed_flagged=embed_flagged,
        )
        await self.mount_entry(UserMessage(display))
        if ok := [m.raw for m in parts.mentions if not m.flagged]:
            await self.notice(f"📎 attached {', '.join(ok)}")
        if flagged := [m.raw for m in parts.flagged]:
            how = "⚠ embedded" if embed_flagged else "🔗 linked (not read)"
            await self.notice(f"{how} {', '.join(flagged)}", "warning")
        await self._end_message()
        self._plan = None
        self.busy = True
        try:
            resp = await self.session.prompt(blocks)
        except ProviderWaitError as exc:
            await self.notice(
                "Turn stopped: the provider refused the request, and goose would have waited "
                f"{fmt_wait(exc.wait.seconds)} to retry.\n{exc.wait.details}\n"
                "Resend your prompt once the limit resets, or switch model with Ctrl+O.",
                "error",
            )
        except Exception as exc:
            await self.notice(f"Prompt failed: {exc}", "error")
        else:
            if resp.stop_reason != "end_turn":
                await self.notice(f"⏹ stopped: {resp.stop_reason}", "warning")
        finally:
            await self._end_message()  # finish rendering before reporting the turn done
            self.busy = False
            self.refresh_status()

    async def _end_message(self) -> None:
        message, self._message, self._thought = self._message, None, None
        if message is not None:
            await message.finish()

    # ================================================================ ClientEvents
    async def on_session_update(self, session_id: str, update: SessionUpdate) -> None:  # noqa: PLR0912
        match update.session_update:
            case "agent_message_chunk":
                self._thought = None
                text = getattr(update.content, "text", None)
                if text is None:
                    return
                if self._message is None:
                    self._message = AgentMessage()
                    await self.mount_entry(self._message)
                await self._message.add_chunk(text)
            case "agent_thought_chunk":
                if not self.show_thoughts:
                    return
                text = getattr(update.content, "text", None)
                if text is None:
                    return
                if self._thought is None:
                    await self._end_message()
                    self._thought = ThoughtBlock()
                    await self.mount_entry(self._thought)
                self._thought.add_chunk(text)
            case "user_message_chunk":
                # Replayed history from session/load.
                if text := getattr(update.content, "text", None):
                    await self._end_message()
                    await self.mount_entry(UserMessage(text))
            case "tool_call":
                await self._end_message()
                widget = ToolCallWidget(update)  # type: ignore[arg-type]
                self._tools[widget.tool_call_id] = widget
                await self.mount_entry(widget)
                self._note_app(update.field_meta, widget)
            case "tool_call_update":
                widget = self._tools.get(update.tool_call_id)  # type: ignore[union-attr]
                if widget is None:
                    # Still record the app (e.g. a replay without the initial tool_call).
                    self._note_app(update.field_meta, None, update.tool_call_id)  # type: ignore[union-attr]
                    return
                widget.apply(update)  # type: ignore[arg-type]
                self._note_app(update.field_meta, widget)
                if (
                    update.status == "completed"  # type: ignore[union-attr]
                    and widget.kind in ("edit", "delete", "move")
                    and self.config.ide.open_edited_files
                    and widget.locations
                ):
                    path, line = widget.locations[0]
                    await open_in_editor(self.term, Path(path), line)
            case "plan":
                if self._plan is None:
                    await self._end_message()
                    self._plan = PlanWidget()
                    await self.mount_entry(self._plan)
                self._plan.set_entries(update.entries)  # type: ignore[union-attr]
            case "available_commands_update":
                self.available_commands = list(update.available_commands)  # type: ignore[union-attr]
            case "current_mode_update":
                self.session.apply_mode(update.current_mode_id)  # type: ignore[union-attr]
                self.refresh_status()
            case "config_option_update":
                self.session.apply_config_options(update.config_options)  # type: ignore[union-attr]
                self.refresh_status()
            case "usage_update":
                self.usage = (update.used, update.size)  # type: ignore[union-attr]
                self.refresh_status()
            case "session_info_update":
                if update.title:  # type: ignore[union-attr]
                    self.session_title = update.title  # type: ignore[union-attr]
                    self.refresh_status()
            case "notice":
                await self.notice(
                    f"{update.title}" + (f": {update.description}" if update.description else ""),  # type: ignore[union-attr]
                    str(update.severity),  # type: ignore[union-attr]
                )
            case _:
                pass

    def _note_app(
        self, meta: object, widget: ToolCallWidget | None, tool_call_id: str = ""
    ) -> None:
        """Record an MCP App advertised in a tool call's ``_meta`` (Goose extension)."""
        call_id = widget.tool_call_id if widget is not None else tool_call_id
        title = widget.title_text if widget is not None else ""
        app = parse_mcp_app(meta, tool_call_id=call_id, title=title)
        if app is None:
            return
        if widget is not None and widget.mcp_app is None:
            widget.set_mcp_app(app)
        if not any(a.tool_call_id == call_id for a in self.apps):
            self.apps.append(app)

    async def ask_permission(
        self,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        *,
        always_note: str | None = None,
        warning: str | None = None,
    ) -> PermissionDecision:
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        def _done(result: str | None) -> None:
            if not future.done():
                future.set_result(result)

        self.bell()
        screen = PermissionScreen(
            tool_call, options, cwd=self.cwd, always_note=always_note, warning=warning
        )
        await self.push_screen(screen, callback=_done)
        decision = PermissionDecision(option_id=await future)
        self.refresh_status()  # a new Standing Grant shows in the badge
        return decision

    def on_file_written(self, path: Path) -> None:
        self.call_later(self.notice, f"✏️  wrote {path}")
        if self.config.ide.open_edited_files:
            self.run_worker(open_in_editor(self.term, path), group="open")

    def on_terminal_started(self, terminal_id: str, display: str) -> None:
        self.call_later(self.notice, f"⚡ {terminal_id}: {display}")

    # ================================================================ clipboard
    def copy_to_clipboard(self, text: str) -> None:
        super().copy_to_clipboard(text)  # OSC 52
        if self._clipboard_routes:
            self.run_worker(
                copy_with_helpers(text, self._clipboard_routes), group="clipboard", exclusive=True
            )

    @on(events.TextSelected)
    def copy_transcript_selection(self) -> None:
        """Copy on select. Textual sends this on every mouse-up, selection or not."""
        selections = self.screen.selections
        if selections is self._copied_selection:
            return  # e.g. a scrollbar drag: don't overwrite whatever was copied since
        self._copied_selection = selections
        self._copy_selected(self.screen.get_selected_text())

    @on(events.Click)
    def copy_multi_click_selection(self, event: events.Click) -> None:
        if event.chain > 1:  # double/triple click selects only after the mouse-up
            self.copy_transcript_selection()

    @on(PromptInput.TextSelected)
    def copy_prompt_selection(self, event: PromptInput.TextSelected) -> None:
        self._copy_selected(event.text)

    def _copy_selected(self, text: str | None) -> None:
        if not text or not text.strip():
            return
        self.copy_to_clipboard(text)
        self.notify(f"Copied {len(text):,} character{'s' if len(text) != 1 else ''}", timeout=1.5)
        if len(self.screen_stack) == 1:  # the click took focus; let a paste land in the prompt
            self.query_one(PromptInput).focus()

    # ================================================================ terminal
    def legacy_mouse_seen(self) -> None:
        """The terminal forgot the mouse encoding; called on Textual's input thread."""
        self.call_later(self._request_sgr_mouse)

    def _request_sgr_mouse(self) -> None:
        if self._driver is not None:
            self._driver.write(SGR_MOUSE)
            self._driver.flush()

    # ================================================================ actions
    async def action_interrupt(self) -> None:
        if self.busy:
            await self.session.cancel()
            await self.notice("Cancelling…", "warning")

    async def action_ctrl_c(self) -> None:
        if self.busy:
            await self.action_interrupt()
            return
        now = time.monotonic()
        if now - self._last_ctrl_c < 2.0:
            await self.action_quit()
            return
        self._last_ctrl_c = now
        self.notify("Press Ctrl+C again to quit", timeout=2)

    async def action_clear_transcript(self) -> None:
        await self._end_message()
        await self.transcript.remove_children()
        self._tools.clear()
        self._plan = None

    # ------------------------------------------------------------- model picker
    def model_option(self) -> ConfigOption | None:
        return find_option(self.session.config_options, "model")

    def action_pick_model(self) -> None:
        """Switch model, or provider, without touching the prompt being typed (#25, #32)."""
        option = self.model_option()
        provider = self.session.option("provider")
        choices = option_choices(option) if option is not None else []
        if not choices and provider is None:
            self.notify("This agent doesn't offer a model choice over ACP.", severity="warning")
            return
        current = option.current_value if option is not None else None

        def _chosen(value: str | None) -> None:
            if value == PICK_PROVIDER:
                self.action_pick_provider()
            elif value and value != current:
                # Same path as /model: runs in a worker, never blocks typing.
                self.run_command(f"/model {shlex.quote(value)}")

        self.push_screen(
            ModelPickerScreen(
                choices,
                current if isinstance(current, str) else None,
                notes=model_notes(self.proxy_usage),
                provider=str(provider.current_value) if provider is not None else None,
            ),
            callback=_chosen,
        )

    def action_pick_provider(self) -> None:
        """Choose a provider, switch to it in place, then pick one of its models (#32)."""
        provider = self.session.option("provider")
        if provider is None:
            self.notify("This agent doesn't offer a provider choice over ACP.", severity="warning")
            return
        current = str(provider.current_value)

        def _chosen(value: str | None) -> None:
            if not value or value == current:
                return

            def _then() -> None:  # only if the switch worked: the new provider's models
                if self.session.option_value("provider") == value:
                    self.action_pick_model()

            self.run_command(f"/provider {shlex.quote(value)}", then=_then)

        self.push_screen(
            ModelPickerScreen(option_choices(provider), current, heading="Switch provider"),
            callback=_chosen,
        )

    def pick_session(
        self, choices: list[Choice], *, model: str | None = None, provider: str | None = None
    ) -> None:
        """The past-sessions picker (#33): filter, Enter resumes, Esc keeps this session."""

        def _chosen(value: str | None) -> None:
            if not value:
                return
            self.run_command(f"/load {shlex.quote(value)}")
            flags = [*(["--provider", provider] if provider else []), *([model] if model else [])]
            if flags:  # --resume --model/--provider: applied to the resumed session
                self.run_command(shlex.join(["/model", *flags]))

        self.push_screen(
            ModelPickerScreen(choices, self.session.session_id, heading="Resume a session"),
            callback=_chosen,
        )

    def get_system_commands(self, screen: Screen[Any]) -> Iterable[SystemCommand]:
        yield from super().get_system_commands(screen)  # pyright: ignore[reportUnknownMemberType]
        yield SystemCommand(
            "Switch model", "Choose the agent's model (Ctrl+O)", self.action_pick_model
        )
        if self.session.can_list_sessions:
            yield SystemCommand(
                "Resume a session",
                "Pick one of this workspace's past sessions (/load)",
                lambda: self.run_command("/load"),
            )
        if self.session.option("provider") is not None:
            yield SystemCommand(
                "Switch provider",
                "Move this session to another provider",
                self.action_pick_provider,
            )

    # --------------------------------------------------------------- quitting
    @on(PromptInput.QuitRequested)
    def request_quit(self) -> None:
        """Ctrl+D on an empty prompt: confirm unless turned off (#25)."""
        if not self.config.ui.confirm_quit or prefs.get_bool(SKIP_QUIT_CONFIRM):
            self.run_worker(self.action_quit(), group="quit")
            return

        def _decided(decision: QuitDecision | None) -> None:
            if decision is None or not decision.quit:
                return
            if decision.dont_ask_again:
                prefs.set_value(SKIP_QUIT_CONFIRM, True)
            self.run_worker(self.action_quit(), group="quit")

        self.push_screen(QuitScreen(), callback=_decided)

    def action_toggle_thoughts(self) -> None:
        self.show_thoughts = not self.show_thoughts
        for block in self.query(ThoughtBlock):
            block.display = self.show_thoughts
        self.notify(f"Thoughts {'shown' if self.show_thoughts else 'hidden'}", timeout=1.5)

    async def action_quit(self) -> None:
        await self.shutdown()
        self.exit()

    async def on_unmount(self) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        if self._shut_down:
            return
        self._shut_down = True
        if self.busy:
            await self.session.cancel()
        with contextlib.suppress(Exception):  # best-effort teardown
            await asyncio.wait_for(self.session.close(), timeout=5)
