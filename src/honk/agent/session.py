"""Lifecycle of one agent subprocess and its ACP session."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from acp import PROTOCOL_VERSION, RequestError, spawn_agent_process
from acp.schema import (
    ClientCapabilities,
    FileSystemCapabilities,
    Implementation,
    InitializeResponse,
    PromptCapabilities,
    PromptResponse,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionModeState,
)

from honk import __version__
from honk.agent.client import HonkClient
from honk.agent.goose_log import GooseLog
from honk.agent.options import find_option, resolve_value
from honk.config import log_dir

if TYPE_CHECKING:
    from acp.client.connection import ClientSideConnection
    from acp.interfaces import Client

    from honk.agent.client import ClientEvents
    from honk.agent.goose_log import ProviderWait
    from honk.agent.prompt import PromptBlock
    from honk.config import ClientConfig, Config

type ConfigOption = SessionConfigOptionSelect | SessionConfigOptionBoolean


class AgentStartError(RuntimeError):
    """The agent process could not be started or did not complete the handshake."""


class OptionUnavailableError(RuntimeError):
    """The agent doesn't advertise the config option asked for (e.g. no ``provider``)."""

    def __init__(self, key: str) -> None:
        super().__init__(f"this agent doesn't offer a {key} choice over ACP")
        self.key = key


class ProviderWaitError(RuntimeError):
    """The Turn was ended because goose was about to sit out a long Provider wait (#52)."""

    def __init__(self, wait: ProviderWait) -> None:
        super().__init__(wait.details)
        self.wait = wait


@dataclass(frozen=True, slots=True)
class ProviderSwitch:
    """What :meth:`AgentSession.switch_provider` changed; ``None`` where unknown."""

    provider_before: str | None
    provider: str | None
    model_before: str | None
    model: str | None


@dataclass(frozen=True, slots=True)
class PastSession:
    """One entry of the agent's ``session/list`` (#33); Goose fills the optional fields."""

    session_id: str
    title: str | None = None
    updated_at: datetime | None = None
    messages: int | None = None
    provider: str | None = None
    model: str | None = None
    snippet: str | None = None

    @property
    def label(self) -> str:
        """What a person recognises the session by: its title, else its last message."""
        return self.title or self.snippet or self.session_id


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _meta(meta: dict[str, Any] | None, key: str) -> str | None:
    value = (meta or {}).get(key)
    return value if isinstance(value, str) and value else None


def agent_error_text(exc: BaseException) -> str:
    """An agent's JSON-RPC error with its ``data``, which is where Goose puts the reason.

    ``RequestError`` alone prints as "Internal error"; the data says e.g. "Failed to get
    provider: Configuration value not found: GOOGLE_API_KEY".
    """
    if not isinstance(exc, RequestError) or exc.data in (None, "", {}):
        return str(exc)
    data = exc.data if isinstance(exc.data, str) else json.dumps(exc.data)
    return data if str(exc) in ("Internal error", "") else f"{exc}: {data}"


def client_capabilities(cfg: ClientConfig) -> ClientCapabilities:
    """What the ``initialize`` handshake advertises; mirrors HonkClient's enforcement."""
    return ClientCapabilities(
        fs=FileSystemCapabilities(read_text_file=cfg.fs_read, write_text_file=cfg.fs_write),
        terminal=cfg.terminal,
    )


def resolve_command(command: list[str]) -> list[str]:
    exe, *rest = command
    resolved = shutil.which(exe)
    if resolved is None:
        raise AgentStartError(
            f"agent executable {exe!r} not found on PATH. "
            "Install goose (https://block.github.io/goose/) or set [agent].command in the config."
        )
    return [resolved, *rest]


def _tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


class AgentSession:
    def __init__(self, config: Config, cwd: Path, events: ClientEvents) -> None:
        self.config = config
        self.cwd = cwd.resolve()
        self.client = HonkClient(config, self.cwd, events)
        self._stack = AsyncExitStack()
        self._conn: ClientSideConnection | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.init: InitializeResponse | None = None
        self.session_id: str | None = None
        self.modes: SessionModeState | None = None
        self.config_options: list[ConfigOption] = []
        self._created = datetime.now()
        self.stderr_log = log_dir() / f"agent-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}.log"

    # ------------------------------------------------------------ properties
    @property
    def conn(self) -> ClientSideConnection:
        if self._conn is None:
            raise RuntimeError("agent not started")
        return self._conn

    @property
    def agent_name(self) -> str:
        info = self.init.agent_info if self.init else None
        if info is None:
            return Path(self.config.agent.command[0]).stem
        return f"{info.title or info.name} {info.version}".strip()

    @property
    def prompt_capabilities(self) -> PromptCapabilities:
        caps = self.init.agent_capabilities if self.init else None
        return (caps.prompt_capabilities if caps else None) or PromptCapabilities()

    @property
    def can_load_session(self) -> bool:
        caps = self.init.agent_capabilities if self.init else None
        return bool(caps and caps.load_session)

    @property
    def can_list_sessions(self) -> bool:
        caps = self.init.agent_capabilities if self.init else None
        session_caps = caps.session_capabilities if caps else None
        return bool(session_caps and session_caps.list is not None)

    # ------------------------------------------------------------ lifecycle
    def _agent_env(self) -> dict[str, str]:
        env = {**os.environ, **self.config.agent.env}
        if self.config.proxy.enabled:  # route the agent's provider through the proxy (#24)
            env[self.config.proxy.agent_host_env] = self.config.proxy.base_url
        return env

    async def start(self) -> InitializeResponse:
        argv = resolve_command(self.config.agent.command)
        self.stderr_log.parent.mkdir(parents=True, exist_ok=True)
        stderr = self._stack.enter_context(self.stderr_log.open("ab"))
        try:
            conn, proc = await self._stack.enter_async_context(
                spawn_agent_process(
                    cast("Client", self.client),
                    argv[0],
                    *argv[1:],
                    env=self._agent_env(),
                    cwd=self.cwd,
                    transport_kwargs={"stderr": stderr.fileno()},
                )
            )
        except OSError as exc:
            await self._stack.aclose()
            raise AgentStartError(f"failed to launch {argv[0]}: {exc}") from exc
        self._conn, self.process = conn, proc
        try:
            self.init = await asyncio.wait_for(
                conn.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=client_capabilities(self.config.client),
                    client_info=Implementation(name="honk", title="honk", version=__version__),
                ),
                timeout=self.config.agent.startup_timeout,
            )
        except (TimeoutError, RequestError, ConnectionError, EOFError) as exc:
            detail = _tail(self.stderr_log)
            await self.close()
            msg = f"agent did not complete ACP initialize: {exc!r}"
            raise AgentStartError(f"{msg}\n{detail}" if detail else msg) from exc
        return self.init

    async def new_session(self) -> str:
        self.client.reset_session()
        resp = await self.conn.new_session(cwd=str(self.cwd), mcp_servers=[])
        self.session_id = resp.session_id
        self.modes = resp.modes
        self.config_options = list(resp.config_options or [])
        return resp.session_id

    async def load_session(self, session_id: str) -> None:
        if not self.can_load_session:
            raise RuntimeError("agent does not support session/load")
        self.client.reset_session()  # nothing approved survives into the loaded session
        resp = await self.conn.load_session(
            cwd=str(self.cwd), session_id=session_id, mcp_servers=[]
        )
        await self.client.drain_updates()  # history replay arrives as session/update
        self.session_id = session_id
        if resp is not None:  # pyright: ignore[reportUnnecessaryComparison]
            self.modes = resp.modes
            self.config_options = list(resp.config_options or [])

    async def list_sessions(self, limit: int = 200) -> list[PastSession]:
        """This workspace's past sessions, newest first, as the agent lists them (#33).

        Follows ``next_cursor`` up to *limit* entries. Asks Goose for each session's last
        message too (an extension other agents ignore), for sessions without a title.
        """
        if not self.can_list_sessions:
            raise RuntimeError("agent does not support session/list")
        out: list[PastSession] = []
        cursor: str | None = None
        while len(out) < limit:
            resp = await self.conn.list_sessions(
                cwd=str(self.cwd), cursor=cursor, goose={"includeLastMessageSnippet": True}
            )
            for info in resp.sessions:
                meta = info.field_meta
                count = (meta or {}).get("messageCount")
                out.append(
                    PastSession(
                        session_id=info.session_id,
                        title=info.title or None,
                        updated_at=_parse_time(info.updated_at),
                        messages=count if isinstance(count, int) else None,
                        provider=_meta(meta, "providerId"),
                        model=_meta(meta, "modelId"),
                        snippet=_meta(meta, "lastMessageSnippet"),
                    )
                )
            if not (cursor := resp.next_cursor):
                break
        epoch = datetime.min.replace(tzinfo=UTC)
        out.sort(key=lambda s: s.updated_at or epoch, reverse=True)  # stable: agent order kept
        return out[:limit]

    async def prompt(self, blocks: list[PromptBlock]) -> PromptResponse:
        """Run one Turn. Raises :class:`ProviderWaitError` rather than sit out a used-up quota."""
        if self.session_id is None:
            await self.new_session()
        assert self.session_id is not None  # noqa: S101
        goose_log = GooseLog(self._agent_env(), self._created)
        await asyncio.to_thread(goose_log.skip_to_end)
        self.client.begin_turn()
        watch = asyncio.create_task(self._cancel_on_long_wait(goose_log, self.session_id))
        try:
            resp = await self.conn.prompt(
                session_id=self.session_id, prompt=cast("list[Any]", blocks)
            )
            # Updates sent before the response may still be queued; apply them first.
            await self.client.drain_updates()
        finally:
            watch.cancel()
            self.client.end_turn()
        if resp.stop_reason == "cancelled" and watch.done():
            raise ProviderWaitError(watch.result())
        return resp

    async def _cancel_on_long_wait(self, goose_log: GooseLog, session_id: str) -> ProviderWait:
        wait = await goose_log.long_wait(session_id)
        await self.cancel()
        return wait

    async def cancel(self) -> None:
        if self.session_id is not None and self._conn is not None:
            await self._conn.cancel(session_id=self.session_id)

    async def set_mode(self, mode_id: str) -> None:
        if self.session_id is None or self.modes is None:
            raise RuntimeError("agent does not expose session modes")
        if mode_id not in {m.id for m in self.modes.available_modes}:
            raise ValueError(f"unknown mode {mode_id!r}")
        await self.conn.set_session_mode(session_id=self.session_id, mode_id=mode_id)
        self.modes = self.modes.model_copy(update={"current_mode_id": mode_id})

    async def set_config_option(self, config_id: str, value: str | bool) -> None:
        if self.session_id is None:
            raise RuntimeError("no session")
        resp = await self.conn.set_config_option(
            config_id=config_id, session_id=self.session_id, value=value
        )
        if resp is not None:  # pyright: ignore[reportUnnecessaryComparison]
            self.config_options = list(resp.config_options)

    def option(self, key: str) -> ConfigOption | None:
        """The config option with id *key*, else the first with category *key*."""
        return find_option(self.config_options, key)

    def option_value(self, key: str) -> str | None:
        opt = self.option(key)
        return str(opt.current_value) if opt is not None else None

    async def choose(self, key: str, raw: str, *, custom: bool = False) -> str | bool:
        """Check *raw* against option *key*'s choices (#31), set it, and return the value sent.

        Raises :class:`OptionUnavailableError`, :class:`~honk.agent.options.InvalidValueError`
        (nothing is sent), or the agent's ``RequestError`` (see :func:`agent_error_text`).
        """
        opt = self.option(key)
        if opt is None:
            raise OptionUnavailableError(key)
        value = resolve_value(opt, raw, custom=custom)
        await self.set_config_option(opt.id, value)
        return value

    async def switch_provider(
        self, provider: str, model: str | None = None, *, custom_model: bool = False
    ) -> ProviderSwitch:
        """Move this session to another provider, and optionally model, in place (#32).

        Goes through the agent's ``provider`` config option: Goose 1.61.1 switches the
        session's provider in-process and keeps the conversation, without touching its
        global default. The new provider's models are known only after the switch, so
        *model* is checked against them then; if that fails the provider has already
        changed (the error says so). Session resume (#33) calls this after ``session/load``.
        Agents without a ``provider`` option raise :class:`OptionUnavailableError`; a
        restart-and-``session/load`` fallback for them is future work.
        """
        before = (self.option_value("provider"), self.option_value("model"))
        if self.option("provider") is None:
            raise OptionUnavailableError("provider")
        if provider.strip() != before[0]:
            await self.choose("provider", provider)
        if model is not None:
            await self.choose("model", model, custom=custom_model)
        return ProviderSwitch(
            before[0], self.option_value("provider"), before[1], self.option_value("model")
        )

    def apply_config_options(self, options: list[Any]) -> None:
        self.config_options = list(options)

    def apply_mode(self, mode_id: str) -> None:
        if self.modes is not None:
            self.modes = self.modes.model_copy(update={"current_mode_id": mode_id})

    async def close(self) -> None:
        await self.client.close()
        await self._stack.aclose()
        self._conn = None
