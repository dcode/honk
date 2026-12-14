"""Slash commands handled by honk itself.

Anything not handled here falls through to the agent as plain prompt text; ACP
agents advertise their own commands via ``available_commands_update`` and
receive them as ``/name args`` in a normal prompt.
"""

from __future__ import annotations

import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from honk.agent.options import InvalidValueError, choices
from honk.agent.session import OptionUnavailableError, agent_error_text
from honk.ide import collect_context, open_in_editor
from honk.proxy.client import fetch_usage, fmt_count
from honk.proxy.client import rows as usage_rows
from honk.tui.resume import Startup, session_choices
from honk.tui.widgets import SystemNotice

if TYPE_CHECKING:
    from honk.agent.session import ConfigOption
    from honk.tui.app import HonkApp

type Handler = Callable[[list[str]], Awaitable[None]]

MODEL_USAGE = "/model [--provider <provider>] [--custom] [model]"
NO_PROVIDER = (
    "This agent doesn't offer a provider choice over ACP: set its provider in [agent] env "
    "(e.g. GOOSE_PROVIDER) and restart honk."
)


def parse_model_args(args: list[str]) -> tuple[str | None, bool, list[str]]:
    """``/model`` arguments as ``(provider, custom, model words)``; ValueError on a bad flag.

    Accepts ``--provider p`` or ``--provider=p`` and ``--custom``, anywhere. Any other
    argument starting with ``-`` is an error, so a flag is never sent as a model (#31).
    """
    provider: str | None = None
    custom = False
    words: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg == "--custom":
            custom = True
        elif arg == "--provider" or arg.startswith("--provider="):
            value = arg.partition("=")[2] if "=" in arg else next(rest, "")
            if not value or value.startswith("-"):
                raise ValueError("--provider needs a provider name")
            provider = value
        elif arg.startswith("-"):
            raise ValueError(f"/model doesn't take {arg.split('=', maxsplit=1)[0]}")
        else:
            words.append(arg)
    return provider, custom, words


@dataclass(frozen=True, slots=True)
class LocalCommand:
    name: str
    usage: str
    help: str
    handler: Handler


class CommandRouter:
    def __init__(self, app: HonkApp) -> None:
        self.app = app
        self.commands: dict[str, LocalCommand] = {}
        for name, usage, help_, fn in [
            ("help", "/help", "Show this help", self.cmd_help),
            ("quit", "/quit", "Exit honk (also /exit, Ctrl+C twice)", self.cmd_quit),
            ("exit", "/exit", "", self.cmd_quit),
            ("new", "/new", "Start a fresh agent session", self.cmd_new),
            ("clear", "/clear", "Clear the transcript (session continues)", self.cmd_clear),
            ("mode", "/mode [id]", "List or switch agent session modes", self.cmd_mode),
            (
                "config",
                "/config [id [--custom] value]",
                "List or set agent config options (values are checked against the choices)",
                self.cmd_config,
            ),
            (
                "model",
                "/model [--provider p] [--custom] [model]",
                "Pick, or set, the model (and provider); --custom sends an unlisted model",
                self.cmd_model,
            ),
            (
                "provider",
                "/provider [name]",
                "Pick or switch the agent's provider",
                self.cmd_provider,
            ),
            ("context", "/context", "Show detected editor/git context", self.cmd_context),
            ("open", "/open path[:line]", "Open a file in the hosting editor", self.cmd_open),
            (
                "load",
                "/load [session-id]",
                "Resume a past session in this workspace (no id: pick one)",
                self.cmd_load,
            ),
            ("yolo", "/yolo", "Toggle auto-approve of every tool call", self.cmd_yolo),
            (
                "permissions",
                "/permissions [revoke N|name|all | clear]",
                "List or revoke Standing Grants",
                self.cmd_permissions,
            ),
            ("log", "/log", "Show the agent stderr log path", self.cmd_log),
            ("proxy", "/proxy", "Show rate-limit proxy usage and limits", self.cmd_proxy),
            ("app", "/app [n]", "List interactive MCP Apps from tool results", self.cmd_app),
        ]:
            self.commands[name] = LocalCommand(name, usage, help_, fn)

    @staticmethod
    def _split(line: str) -> list[str]:
        try:
            return shlex.split(line[1:])
        except ValueError:
            return line[1:].split()

    def handles(self, line: str) -> bool:
        """Whether *line* is ours to run (a local or unknown command), decided synchronously.

        False means it should go to the agent as prompt text: either not a command at all,
        or a command the agent advertised.
        """
        if not line.startswith("/") or not (argv := self._split(line)):
            return False
        name = argv[0].lower()
        return name in self.commands or not any(c.name == name for c in self.app.available_commands)

    async def dispatch(self, line: str) -> bool:
        """Run a local command. Returns False if the line should go to the agent."""
        if not self.handles(line):
            return False
        argv = self._split(line)
        name, args = argv[0].lower(), argv[1:]
        if (cmd := self.commands.get(name)) is None:
            await self.say(f"Unknown command /{name}. Try /help.", "warning")
            return True
        await cmd.handler(args)
        return True

    async def say(self, text: str | Text, severity: str = "info") -> None:
        await self.app.mount_entry(SystemNotice(text, severity=severity))

    async def show(self, table: Table) -> None:
        widget = SystemNotice("")
        await self.app.mount_entry(widget)
        widget.update(table)

    # ----------------------------------------------------------------- handlers
    async def cmd_help(self, _: list[str]) -> None:
        table = Table(title="honk commands", show_header=False, box=None, pad_edge=False)
        table.add_column(style="bold cyan")
        table.add_column()
        for c in self.commands.values():
            if c.help:
                table.add_row(c.usage, c.help)
        for c in self.app.available_commands:
            table.add_row(f"/{c.name}", f"[agent] {c.description}")
        table.add_row("@path", "Attach a file or directory to the prompt")
        table.add_row("Esc", "Cancel the running turn")
        table.add_row("Shift+Enter", "Insert a newline (also Alt+Enter, Ctrl+J)")
        table.add_row("Ctrl+O", "Switch model or provider (also /model, and the Ctrl+P palette)")
        table.add_row("Ctrl+D", "Quit, on an empty prompt")
        await self.show(table)

    async def cmd_quit(self, _: list[str]) -> None:
        await self.app.action_quit()

    async def cmd_new(self, _: list[str]) -> None:
        if self.app.busy:
            await self.say("Cancel the running turn first (Esc).", "warning")
            return
        await self.app.action_clear_transcript()
        sid = await self.app.session.new_session()
        self.app.apps.clear()
        self._forget_session()
        await self.say(f"New session {sid}")

    def _forget_session(self) -> None:
        """Drop what honk shows about the previous session (its approvals reset in session)."""
        self.app.session_title = None
        self.app.usage = None
        self.app.refresh_status()

    async def cmd_clear(self, _: list[str]) -> None:
        await self.app.action_clear_transcript()

    async def cmd_mode(self, args: list[str]) -> None:
        modes = self.app.session.modes
        if modes is None:
            await self.say("This agent does not expose session modes.", "warning")
            return
        if not args:
            table = Table(show_header=False, box=None)
            for m in modes.available_modes:
                marker = "▶" if m.id == modes.current_mode_id else " "
                table.add_row(marker, m.id, m.description or m.name)
            await self.show(table)
            return
        try:
            await self.app.session.set_mode(args[0])
        except (ValueError, RuntimeError) as exc:
            await self.say(str(exc), "error")
            return
        self.app.refresh_status()
        await self.say(f"Mode → {args[0]}")

    async def cmd_config(self, args: list[str]) -> None:
        opts = self.app.session.config_options
        if not opts:
            await self.say("This agent does not expose config options.", "warning")
            return
        if len(args) < 2:
            table = Table(box=None)
            table.add_column("id", style="bold")
            table.add_column("value")
            table.add_column("choices", style="dim")
            for o in opts:
                values = ", ".join(c.value for c in choices(o))
                table.add_row(o.id, str(o.current_value), values[:200])
            await self.show(table)
            return
        cid, rest = args[0], args[1:]
        opt = next((o for o in opts if o.id == cid), None)
        if opt is None:
            await self.say(f"Unknown config option {cid!r}", "error")
            return
        custom = rest[0] == "--custom"
        await self._set_option(opt, " ".join(rest[1:] if custom else rest), custom=custom)

    async def _set_option(self, opt: ConfigOption, raw: str, *, custom: bool = False) -> None:
        """Check *raw* against *opt*'s choices (#31), then send it to the agent."""
        try:
            value = await self.app.session.choose(opt.id, raw, custom=custom)
        except InvalidValueError as exc:
            await self.say(self._invalid(exc, custom=custom), "error")
            return
        except Exception as exc:
            await self.say(f"Failed: {agent_error_text(exc)}", "error")
            return
        self.app.refresh_status()
        await self.say(f"{opt.id} → {value}")

    @staticmethod
    def _invalid(exc: InvalidValueError, *, custom: bool = False) -> str:
        hint = "" if custom or exc.suggestions else f" (/config lists the {exc.option_id} choices)"
        return f"{exc}{hint}"

    async def cmd_model(self, args: list[str]) -> None:
        session = self.app.session
        if session.option("model") is None and session.option("provider") is None:
            await self.say("This agent does not expose a model option over ACP.", "warning")
            return
        if not args:
            self.app.action_pick_model()  # the same picker as Ctrl+O (#32)
            return
        try:
            provider, custom, words = parse_model_args(args)
        except ValueError as exc:
            await self.say(f"{exc}. Usage: {MODEL_USAGE}", "warning")
            return
        if provider is not None:
            await self.switch_provider(provider, " ".join(words) or None, custom=custom)
        elif not words:
            await self.say(f"Usage: {MODEL_USAGE}", "warning")
        elif (opt := session.option("model")) is None:
            await self.say("This agent does not expose a model option over ACP.", "warning")
        else:
            await self._set_option(opt, " ".join(words), custom=custom)

    async def cmd_provider(self, args: list[str]) -> None:
        if not args:
            if self.app.session.option("provider") is None:
                await self.say(NO_PROVIDER, "warning")
            else:
                self.app.action_pick_provider()
            return
        await self.switch_provider(" ".join(args))

    async def switch_provider(
        self, provider: str, model: str | None = None, *, custom: bool = False
    ) -> bool:
        """Switch provider (and model) in place, reporting the outcome (#32). True if done."""
        session = self.app.session
        before = session.option_value("provider")
        try:
            done = await session.switch_provider(provider, model, custom_model=custom)
        except OptionUnavailableError:
            await self.say(NO_PROVIDER, "warning")
            return False
        except Exception as exc:
            text = (
                self._invalid(exc, custom=custom)
                if isinstance(exc, InvalidValueError)
                else (agent_error_text(exc))
            )
            now = session.option_value("provider")
            if now != before:  # the provider changed; only the model failed
                self.app.refresh_status()
                await self.say(
                    f"provider → {now}, model {session.option_value('model')}. "
                    f"Model not changed: {text}",
                    "warning",
                )
            else:
                await self.say(f"Provider not changed: {text}", "error")
            return False
        self.app.refresh_status()
        if done.provider == done.provider_before:
            await self.say(f"provider {done.provider} · model → {done.model}")
        else:
            await self.say(f"provider → {done.provider} · model {done.model}")
        return True

    async def cmd_context(self, _: list[str]) -> None:
        app = self.app
        snap = await collect_context(app.cwd, app.config.ide, app.term)
        app.snapshot = snap
        t = Text()
        term = app.term
        t.append("terminal: ", style="bold")
        t.append(f"{term.host.value} on {term.os_name}")
        if badges := term.badges():
            t.append(f" [{', '.join(badges)}]")
        t.append("\neditor cli: ", style="bold")
        t.append(term.editor_cli or "—")
        t.append("\ncontext source: ", style="bold")
        t.append(snap.source)
        if snap.captured_at:
            t.append(f" (state written {snap.captured_at:%H:%M:%S} UTC)", style="dim")
        if snap.detail:
            t.append(f"\n  {snap.detail}", style="dim")
        for ed in snap.editors:
            t.append(f"\n  {'▶' if ed.active else ' '} {ed.path}")
        if snap.modified:
            t.append("\nmodified:", style="bold")
            for p in snap.modified:
                t.append(f"\n    {p}")
        t.append("\nmcp apps seen: ", style="bold")
        t.append(str(len(app.apps)) + (" (/app to list)" if app.apps else ""))
        for note in term.notes:
            t.append(f"\nnote: {note}", style="dim")
        await self.say(t)

    async def cmd_open(self, args: list[str]) -> None:
        if not args:
            await self.say("Usage: /open path[:line]", "warning")
            return
        target, sep, line_s = args[0].rpartition(":")
        if not sep or not line_s.isdigit():  # no line suffix (or a Windows drive colon)
            target, line_s = args[0], ""
        path = Path(target).expanduser()  # noqa: ASYNC240 - expanduser only
        if not path.is_absolute():
            path = self.app.cwd / path
        line = int(line_s) if line_s else None
        if not await open_in_editor(self.app.term, path, line):
            await self.say("No editor CLI available (not in a VS Code terminal?).", "warning")

    async def cmd_load(self, args: list[str]) -> None:
        if self.app.busy:
            await self.say("Cancel the running turn first (Esc).", "warning")
            return
        if args:
            await self.resume(args[0])
        else:
            await self.pick_session()

    # --------------------------------------------------------- resume (#33)
    async def start(self, startup: Startup) -> None:
        """Start the run's first session: new, resumed, or picked; then model/provider."""
        session = self.app.session
        target = startup.resume or None
        if startup.continue_last:
            target = await self._newest_session_id()
        if target is None or not await self.resume(target):
            await session.new_session()
            if startup.resume == "":  # bare --resume: pick, with a usable session meanwhile
                await self.pick_session(model=startup.model, provider=startup.provider)
        if startup.model or startup.provider:
            await self._apply_model(startup.model, startup.provider)

    async def _newest_session_id(self) -> str | None:
        session = self.app.session
        if not session.can_list_sessions:
            await self.say(
                "This agent can't list past sessions; resume one by id: honk --resume <id>. "
                "Started a new session.",
                "warning",
            )
            return None
        try:
            past = await session.list_sessions(limit=1)
        except Exception as exc:
            await self.say(f"Couldn't list past sessions: {agent_error_text(exc)}", "error")
            return None
        if not past:
            await self.say("No past session in this workspace; started a new one.")
            return None
        return past[0].session_id

    async def resume(self, session_id: str) -> bool:
        """Load *session_id* (history replays into the transcript). False if it didn't."""
        session = self.app.session
        if not session.can_load_session:
            await self.say(
                f"This agent can't resume sessions (no session/load); {session_id} not loaded.",
                "warning",
            )
            return False
        await self.app.action_clear_transcript()
        self.app.apps.clear()  # the replay re-announces the session's apps
        try:
            await session.load_session(session_id)
        except Exception as exc:
            await self.say(f"Couldn't resume {session_id}: {agent_error_text(exc)}", "error")
            return False
        self._forget_session()
        on = [v for v in (session.option_value("provider"), session.option_value("model")) if v]
        where = f" on {' · '.join(on)}" if on else ""
        await self.say(f"Resumed session {session_id}{where}. Nothing earlier is approved.")
        return True

    async def pick_session(self, *, model: str | None = None, provider: str | None = None) -> None:
        """Open the picker of this workspace's past sessions; Esc keeps the current one."""
        session = self.app.session
        if not session.can_list_sessions:
            await self.say(
                "This agent can't list past sessions. Usage: /load <session-id>", "warning"
            )
            return
        try:
            past = await session.list_sessions()
        except Exception as exc:
            await self.say(f"Couldn't list past sessions: {agent_error_text(exc)}", "error")
            return
        past = [p for p in past if p.session_id != session.session_id]
        if not past:
            await self.say("No past session in this workspace to resume.")
            return
        self.app.pick_session(session_choices(past), model=model, provider=provider)

    async def _apply_model(self, model: str | None, provider: str | None) -> None:
        if provider is not None:
            await self.switch_provider(provider, model)
        elif model is not None and (opt := self.app.session.option("model")) is not None:
            await self._set_option(opt, model)
        elif model is not None:
            await self.say("This agent does not expose a model option over ACP.", "warning")

    async def cmd_yolo(self, _: list[str]) -> None:
        policy = self.app.session.client.policy
        policy.yolo = not policy.yolo
        self.app.refresh_status()
        state = "ON — every tool call is auto-approved" if policy.yolo else "off"
        await self.say(f"yolo {state}", "warning" if policy.yolo else "info")

    async def cmd_app(self, args: list[str]) -> None:
        apps = self.app.apps
        if not apps:
            await self.say(
                "No interactive MCP Apps yet. They appear when a tool's result includes an app "
                "UI (marked 🧩 in the transcript)."
            )
            return
        if not args:
            table = Table(title="MCP Apps this session", box=None)
            table.add_column("#", style="bold cyan", justify="right")
            table.add_column("tool")
            table.add_column("extension")
            table.add_column("resource", style="dim")
            for i, a in enumerate(apps, start=1):
                table.add_row(str(i), a.label, a.extension_name, a.resource_uri)
            await self.show(table)
            return
        if not args[0].isdigit() or not 1 <= int(args[0]) <= len(apps):
            await self.say(f"Usage: /app [n] with n from 1 to {len(apps)}", "warning")
            return
        a = apps[int(args[0]) - 1]
        await self.say(
            f"🧩 {a.label} ({a.extension_name}, {a.resource_uri}): opening apps needs the "
            "browser bridge, which isn't available yet. The tool's text output is shown above.",
            "warning",
        )

    async def cmd_permissions(self, args: list[str]) -> None:
        policy = self.app.session.client.policy
        grants = policy.grants
        if args and args[0] in ("revoke", "clear"):
            selector = "all" if args[0] == "clear" else " ".join(args[1:])
            if not selector:
                await self.say("Usage: /permissions revoke <N|name|all>", "warning")
                return
            removed = grants.revoke(selector)
            self.app.refresh_status()
            if removed:
                names = ", ".join(g.key for g in removed)
                await self.say(f"Revoked {len(removed)} grant(s): {names}")
            else:
                await self.say(f"No Standing Grant matches {selector!r}.", "warning")
            return
        if args:
            await self.say("Usage: /permissions [revoke <N|name|all> | clear]", "warning")
            return
        table = Table(title="Standing Grants", box=None)
        table.add_column("#", style="bold cyan", justify="right")
        table.add_column("tool")
        table.add_column("scope", style="dim")
        for i, g in enumerate(grants, start=1):
            table.add_row(str(i), g.key, g.scope)
        if not len(grants):
            table.add_row("", "(none)", "")
        auto = ", ".join(sorted(policy.auto_kinds)) or "(none)"
        table.caption = f"auto_approve: {auto}" + ("   ⚠ yolo is ON" if policy.yolo else "")
        await self.show(table)

    async def cmd_proxy(self, _: list[str]) -> None:
        proxy = self.app.config.proxy
        if not proxy.enabled:
            await self.say(
                "The rate-limit proxy is off. Set [proxy] enabled = true (see honk init-config).",
                "warning",
            )
            return
        snap = await fetch_usage(proxy.base_url)
        self.app.proxy_usage = snap
        self.app.refresh_status()
        if snap is None:
            await self.say(
                f"No proxy answering on {proxy.base_url}. Start it with `honk proxy serve`.",
                "error",
            )
            return
        table = Table(title=f"proxy {proxy.base_url} → {snap.get('upstream', '?')}", box=None)
        table.add_column("limit")
        table.add_column("used", justify="right")
        table.add_column("of", justify="right")
        for label, used, limit in usage_rows(snap):
            table.add_row(label, fmt_count(used), fmt_count(limit) if limit else "—")
        await self.show(table)

    async def cmd_log(self, _: list[str]) -> None:
        await self.say(f"agent stderr: {self.app.session.stderr_log}")
