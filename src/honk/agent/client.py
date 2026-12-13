"""Our implementation of the ACP ``Client`` role.

The agent calls these methods over JSON-RPC. UI concerns are delegated to a
:class:`ClientEvents` sink so this module stays testable without Textual.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from acp import RequestError
from acp.schema import (
    AgentMessageChunk,
    AgentPlanContentUpdate,
    AgentPlanRemovedUpdate,
    AgentPlanUpdate,
    AgentThoughtChunk,
    AllowedOutcome,
    AvailableCommandsUpdate,
    ConfigOptionUpdate,
    CreateTerminalResponse,
    CurrentModeUpdate,
    DeniedOutcome,
    EnvVariable,
    FileEditToolCallContent,
    KillTerminalResponse,
    PermissionOption,
    ReadTextFileResponse,
    ReleaseTerminalResponse,
    RequestPermissionResponse,
    SessionInfoUpdate,
    SessionUpdateCompactionSummaryChunk,
    SessionUpdateCompactionUpdate,
    SessionUpdateNotice,
    TerminalExitStatus,
    TerminalOutputResponse,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UsageUpdate,
    UserMessageChunk,
    WaitForTerminalExitResponse,
    WriteTextFileResponse,
)

from honk.agent.approvals import (
    EditTarget,
    PriorApprovals,
    ToolCallTracker,
    call_paths,
    current_text,
    exec_target,
    targets_for,
)
from honk.agent.envvars import dangerous_env, raw_env, warning_for
from honk.agent.files import NotRegularFileError, SliceTooLargeError, read_text_slice
from honk.agent.grants import GrantStore, grant_for
from honk.agent.paths import PathClass, PathPolicy
from honk.agent.terminals import ShellSyntaxError, TerminalError, TerminalManager, command_argv
from honk.config import default_config_path

if TYPE_CHECKING:
    from acp import Agent

    from honk.config import Config

log = logging.getLogger(__name__)

# Tool kinds that cannot change a file; every other kind, even unspecified, is path-checked (#13).
NON_MUTATING_KINDS = frozenset({"read", "search", "think", "fetch", "switch_mode", "execute"})

# What honk offers when it asks about a client RPC itself (#11).
LOCAL_OPTIONS = [
    PermissionOption(option_id="allow_once", name="Allow once", kind="allow_once"),
    PermissionOption(option_id="allow_always", name="Standing Grant", kind="allow_always"),
    PermissionOption(option_id="reject_once", name="Deny", kind="reject_once"),
]

# Cooperative scheduling for the session/update consumer (see _pump_updates).
UPDATE_SLICE_SECONDS = 0.012
UPDATE_YIELD_SECONDS = 0.004

type SessionUpdate = (
    UserMessageChunk
    | AgentMessageChunk
    | AgentThoughtChunk
    | ToolCallStart
    | ToolCallProgress
    | AgentPlanUpdate
    | AgentPlanContentUpdate
    | AgentPlanRemovedUpdate
    | AvailableCommandsUpdate
    | CurrentModeUpdate
    | ConfigOptionUpdate
    | SessionInfoUpdate
    | UsageUpdate
    | SessionUpdateNotice
    | SessionUpdateCompactionUpdate
    | SessionUpdateCompactionSummaryChunk
)


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    option_id: str | None
    """Selected option, or ``None`` for cancelled."""


class ClientEvents(Protocol):
    """What the UI has to provide."""

    async def on_session_update(self, session_id: str, update: SessionUpdate) -> None: ...

    async def ask_permission(
        self,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        *,
        always_note: str | None = None,
        warning: str | None = None,
    ) -> PermissionDecision: ...

    def on_file_written(self, path: Path) -> None: ...

    def on_terminal_started(self, terminal_id: str, display: str) -> None: ...


@dataclass(slots=True)
class PermissionPolicy:
    """Decides what is approved without asking, and what "Always" means (#10).

    Whatever honk approves on the user's behalf goes to the agent as the agent's
    ``allow_once`` option, so the agent never records a rule of its own; honk's
    Standing Grants are the only "always", and they're visible and revocable.
    """

    auto_kinds: frozenset[str]
    cwd: Path
    yolo: bool = False
    grants: GrantStore = field(default_factory=GrantStore)

    @staticmethod
    def once_option(options: list[PermissionOption]) -> str | None:
        return next((o.option_id for o in options if o.kind == "allow_once"), None)

    def auto_option(
        self,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        *,
        path_class: PathClass = PathClass.ORDINARY,
        confirm: bool = False,
    ) -> str | None:
        """The option to answer with unprompted, if policy allows it.

        A Sensitive Path (#13) or another forced confirmation (*confirm*: Dangerous
        Variables, #12) needs the user: only ``--yolo`` skips it, not ``auto_approve``
        or a Standing Grant.
        """
        once = self.once_option(options)
        if once is None:
            return None  # never auto-answer with allow_always: the agent would persist it
        if self.yolo:
            return once
        if confirm or path_class is PathClass.SENSITIVE:
            return None
        if (tool_call.kind or "other") in self.auto_kinds or self.grants.find(
            tool_call, self.cwd
        ) is not None:
            return once
        return None

    def offerable(
        self,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        path_class: PathClass = PathClass.ORDINARY,
        *,
        confirm: bool = False,
    ) -> list[PermissionOption]:
        """Options to show: no "Always" when the call can't be granted (no name, etc.).

        A Sensitive Path (#13) or another forced confirmation (#12) is confirmed one
        time at a time: Allow once or Deny only.
        """
        if confirm or path_class is PathClass.SENSITIVE:
            return [o for o in options if o.kind in ("allow_once", "reject_once")]
        if grant_for(tool_call, self.cwd) is not None:
            return options
        return [o for o in options if o.kind != "allow_always"]

    def always_note(self, tool_call: ToolCallUpdate) -> str | None:
        grant = grant_for(tool_call, self.cwd)
        if grant is None:
            return None
        if grant.turn_scoped:
            return f'⚠ "Always" approves ANY command from {grant.name} until this Turn ends.'
        return f'"Always" approves {grant.key} {grant.scope}.'

    def record(
        self,
        tool_call: ToolCallUpdate,
        chosen: PermissionOption,
        options: list[PermissionOption],
    ) -> str:
        """Apply the user's choice; returns the option id to send to the agent."""
        if chosen.kind != "allow_always":
            return chosen.option_id
        if (grant := grant_for(tool_call, self.cwd)) is not None:
            self.grants.add(grant)
        return self.once_option(options) or chosen.option_id


class HonkClient:
    """ACP client handlers. Methods are dispatched by name by the SDK."""

    def __init__(self, config: Config, workspace: Path, events: ClientEvents) -> None:
        self.config = config
        self.workspace = workspace.resolve()
        self.events = events
        self.terminals = TerminalManager()
        self.policy = PermissionPolicy(
            auto_kinds=frozenset(config.permissions.auto_approve),
            cwd=self.workspace,
            yolo=config.permissions.yolo,
        )
        self.paths = PathPolicy.for_workspace(self.workspace, default_config_path())
        self.turn_active = False
        self.tracker = ToolCallTracker()
        self.approvals = PriorApprovals()
        self._local_ids = itertools.count(1)
        self.agent: Agent | None = None
        self._updates: asyncio.Queue[tuple[str, SessionUpdate]] = asyncio.Queue()
        self._pump_task: asyncio.Task[None] | None = None
        self._received = 0

    def on_connect(self, conn: Agent) -> None:
        self.agent = conn

    # ----------------------------------------------------------- session/*
    async def session_update(self, session_id: str, update: SessionUpdate, **_: Any) -> None:
        # The SDK runs each notification in its own task, so handlers that await
        # (e.g. streaming markdown) would interleave and reorder chunks. Enqueue
        # synchronously -- before any await -- and apply in order from one consumer.
        if update.session_update in ("tool_call", "tool_call_update") and self.turn_active:
            self.tracker.observe(update)  # type: ignore[arg-type]
        self._updates.put_nowait((session_id, update))
        self._received += 1
        if self._pump_task is None or self._pump_task.done():
            self._pump_task = asyncio.create_task(self._pump_updates())

    async def _pump_updates(self) -> None:
        loop = asyncio.get_running_loop()
        slice_start = loop.time()
        while True:
            if self._updates.empty():
                slice_start = loop.time()  # we're about to idle; start a fresh budget
            session_id, update = await self._updates.get()
            try:
                await self.events.on_session_update(session_id, update)
            except Exception:
                log.exception("session/update handler failed for %s", update.session_update)
            finally:
                self._updates.task_done()
            # A burst of updates would otherwise run back-to-back and starve the UI's
            # input, timers and repaints. Give the loop a real turn every frame budget.
            if loop.time() - slice_start >= UPDATE_SLICE_SECONDS:
                await asyncio.sleep(UPDATE_YIELD_SECONDS)
                slice_start = loop.time()

    async def drain_updates(self, settle: float = 0.05) -> None:
        """Wait until queued updates are applied and the stream has gone quiet.

        Agents (including the Python SDK's agent side) may put a response on the
        wire before notifications they queued earlier, so an empty queue alone
        does not mean the turn's updates have all arrived.
        """
        while True:
            await self._updates.join()
            seen = self._received
            await asyncio.sleep(settle)
            if self._received == seen and self._updates.empty():
                return

    async def close(self) -> None:
        await self.terminals.close()
        if self._pump_task is not None:
            self._pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump_task

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **_: Any,
    ) -> RequestPermissionResponse:
        # Judge (and show) the request with everything the agent said about this call.
        tool_call = self.tracker.merged(tool_call)
        path_class = self._class_of_call(tool_call)
        if path_class is PathClass.PROTECTED:
            return self._reject(tool_call, options)
        flagged = dangerous_env(raw_env(tool_call.raw_input))  # #12
        auto = self.policy.auto_option(
            tool_call, options, path_class=path_class, confirm=bool(flagged)
        )
        if auto is not None:
            self.approvals.add(targets_for(tool_call, self.workspace))
            return RequestPermissionResponse(
                outcome=AllowedOutcome(outcome="selected", option_id=auto)
            )
        shown = self.policy.offerable(tool_call, options, path_class, confirm=bool(flagged))
        note = (
            self.policy.always_note(tool_call)
            if any(o.kind == "allow_always" for o in shown)
            else None
        )
        decision = await self.events.ask_permission(
            tool_call, shown, always_note=note, warning=warning_for(flagged) if flagged else None
        )
        chosen = next((o for o in shown if o.option_id == decision.option_id), None)
        if chosen is None:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        wire = self.policy.record(tool_call, chosen, options)
        if chosen.kind in ("allow_once", "allow_always"):
            # One client RPC with exactly this effect may now proceed unprompted.
            self.approvals.add(targets_for(tool_call, self.workspace))
        return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=wire))

    def _class_of_call(self, tool_call: ToolCallUpdate) -> PathClass:
        """Protected/Sensitive class of the files a mutating tool call would change (#13)."""
        has_diff = any(getattr(item, "type", None) == "diff" for item in tool_call.content or [])
        if (tool_call.kind or "other") in NON_MUTATING_KINDS and not has_diff:
            return PathClass.ORDINARY
        return self.paths.classify_all(call_paths(tool_call, self.workspace))

    @staticmethod
    def _reject(
        tool_call: ToolCallUpdate, options: list[PermissionOption]
    ) -> RequestPermissionResponse:
        """Answer "no" without asking, the way the agent offered it (a Protected Path, #13)."""
        log.warning("refused a request to change a Protected Path: %s", tool_call.title)
        reject = next((o for o in options if o.kind == "reject_once"), None)
        if reject is None:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        return RequestPermissionResponse(
            outcome=AllowedOutcome(outcome="selected", option_id=reject.option_id)
        )

    async def _authorize_locally(
        self,
        tool_call: ToolCallUpdate,
        method: str,
        path_class: PathClass = PathClass.ORDINARY,
        *,
        flagged_env: list[str] | None = None,
    ) -> None:
        """honk's own authorization for a client RPC (ADR-0001, #11).

        Allowed by policy (auto_approve, Standing Grant, --yolo) or by the user in the
        permission dialog; otherwise the RPC fails with ``invalid_params``. A Sensitive
        Path (#13) or Dangerous Variables (*flagged_env*, #12) force a one-off Allow once
        / Deny that only ``--yolo`` skips.
        """
        confirm = bool(flagged_env)
        auto = self.policy.auto_option(
            tool_call, LOCAL_OPTIONS, path_class=path_class, confirm=confirm
        )
        if auto is None:
            shown = self.policy.offerable(tool_call, LOCAL_OPTIONS, path_class, confirm=confirm)
            note = (
                self.policy.always_note(tool_call)
                if any(o.kind == "allow_always" for o in shown)
                else None
            )
            decision = await self.events.ask_permission(
                tool_call,
                shown,
                always_note=note,
                warning=warning_for(flagged_env) if flagged_env else None,
            )
            chosen = next((o for o in shown if o.option_id == decision.option_id), None)
            if chosen is None or chosen.kind not in ("allow_once", "allow_always"):
                raise RequestError.invalid_params({"method": method, "reason": "denied by user"})
            self.policy.record(tool_call, chosen, LOCAL_OPTIONS)
        # The Turn may have ended (or been cancelled) while the user was deciding.
        self._require_turn(method)

    def _local_call(self, **fields: Any) -> ToolCallUpdate:
        return ToolCallUpdate(tool_call_id=f"honk-local-{next(self._local_ids)}", **fields)

    # ------------------------------------------------------------- Turns
    def begin_turn(self) -> None:
        self.turn_active = True

    def end_turn(self) -> None:
        """Called when a Turn ends: expires Turn-scoped grants, approvals and tracking."""
        self.turn_active = False
        self.policy.grants.end_turn()
        self.tracker.clear()
        self.approvals.clear()

    def reset_session(self) -> None:
        """A new or loaded session starts with nothing approved (ADR-0002, #33).

        Ends any Turn state and revokes every Standing Grant, including session-scoped
        ones, so neither ``/new`` nor a resumed session inherits the previous session's
        approvals. Replayed history never creates any. ``/yolo`` is a setting of this
        honk run, not a grant, and stays as it is.
        """
        self.end_turn()
        self.policy.grants.revoke("all")

    def _require_turn(self, method: str) -> None:
        """Active-Turn gate (#11): no acting client RPC outside a Turn."""
        if not self.turn_active:
            raise RequestError.invalid_params({"method": method, "reason": "no active Turn"})

    # --------------------------------------------------------------- fs/*
    def _require(self, capability: str, method: str) -> None:
        """Reject a client method honk doesn't offer (``[client]``, #8).

        Enforced here, not just advertised at ``initialize``: an agent that ignores
        the advertisement still gets ``method_not_found``.
        """
        cfg = self.config.client
        allowed = {"fs_read": cfg.fs_read, "fs_write": cfg.fs_write, "terminal": cfg.terminal}
        if not allowed[capability]:
            raise RequestError.method_not_found(method)

    def _check_path(self, raw: str) -> Path:
        path = Path(raw)
        if not path.is_absolute():
            raise RequestError.invalid_params({"path": "must be absolute"})
        resolved = path.resolve()
        if not self.config.fs.allow_outside_workspace and not resolved.is_relative_to(
            self.workspace
        ):
            raise RequestError.invalid_params(
                {"path": f"{raw} is outside the workspace {self.workspace}"}
            )
        return resolved

    async def read_text_file(
        self,
        session_id: str,
        path: str,
        line: int | None = None,
        limit: int | None = None,
        **_: Any,
    ) -> ReadTextFileResponse:
        self._require("fs_read", "fs/read_text_file")
        self._require_turn("fs/read_text_file")
        resolved = self._check_path(path)
        # Regular files only, streamed, at most READ_LIMIT_BYTES per response (#9).
        try:
            text = await asyncio.to_thread(read_text_slice, resolved, line, limit)
        except (FileNotFoundError, NotADirectoryError):
            raise RequestError.resource_not_found(path) from None
        except NotRegularFileError as exc:
            raise RequestError.invalid_params({"path": f"{path} is {exc}"}) from None
        except SliceTooLargeError as exc:
            raise RequestError.invalid_params({"path": path, "reason": str(exc)}) from None
        except OSError as exc:
            raise RequestError.internal_error({"path": path, "error": str(exc)}) from exc
        return ReadTextFileResponse(content=text)

    async def write_text_file(
        self,
        session_id: str,
        path: str,
        content: str,
        **_: Any,
    ) -> WriteTextFileResponse:
        self._require("fs_write", "fs/write_text_file")
        self._require_turn("fs/write_text_file")
        resolved = self._check_path(path)
        path_class = self.paths.classify(Path(path))  # as given and resolved: stricter wins
        if path_class is PathClass.PROTECTED:
            raise RequestError.invalid_params(
                {"path": f"{path} is a protected path and cannot be written"}
            )
        if not self.approvals.consume(EditTarget(resolved, content)):
            await self._authorize_locally(
                self._local_call(
                    kind="edit",
                    name="fs/write_text_file",
                    title=f"Write {resolved}",
                    locations=[ToolCallLocation(path=str(resolved))],
                    raw_input={
                        "path": str(resolved),
                        "bytes": len(content.encode("utf-8")),
                        "replaces_existing_file": resolved.exists(),
                    },
                    content=[
                        FileEditToolCallContent(
                            type="diff",
                            path=str(resolved),
                            old_text=current_text(resolved),
                            new_text=content,
                        )
                    ],
                ),
                "fs/write_text_file",
                path_class,
            )
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise RequestError.internal_error({"path": path, "error": str(exc)}) from exc
        self.events.on_file_written(resolved)
        return WriteTextFileResponse()

    # --------------------------------------------------------- terminal/*
    async def create_terminal(
        self,
        session_id: str,
        command: str,
        args: list[str] | None = None,
        env: list[EnvVariable] | None = None,
        cwd: str | None = None,
        output_byte_limit: int | None = None,
        **_: Any,
    ) -> CreateTerminalResponse:
        self._require("terminal", "terminal/create")
        self._require_turn("terminal/create")
        workdir = self._check_path(cwd) if cwd else self.workspace
        try:
            # Never a shell (#12): this argv is what's shown and exactly what runs.
            argv = command_argv(command, args)
        except ShellSyntaxError as exc:
            raise RequestError.invalid_params(
                {"method": "terminal/create", "reason": str(exc)}
            ) from None
        env_pairs = [(e.name, e.value) for e in env or []]
        # Dangerous Variables (#12) are confirmed every time: a Prior Approval doesn't
        # count, nor do auto_approve or a Standing Grant; only --yolo skips it.
        flagged = dangerous_env(env_pairs)
        if flagged or not self.approvals.consume(exec_target(command, args, workdir, env_pairs)):
            raw_input: dict[str, Any] = {
                "command": argv[0],
                "args": argv[1:],
                "cwd": str(workdir),
                "env": dict(env_pairs),
            }
            if argv != [command, *(args or [])]:
                raw_input["split_from"] = command  # the agent sent one command line
            await self._authorize_locally(
                self._local_call(
                    kind="execute",
                    name="terminal/create",
                    title=f"Run {shlex.join(argv)}",
                    locations=[ToolCallLocation(path=str(workdir))],
                    raw_input=raw_input,
                ),
                "terminal/create",
                flagged_env=flagged,
            )
        try:
            term = await self.terminals.create(
                argv[0],
                argv[1:],
                cwd=workdir,
                env={e.name: e.value for e in env or []},
                output_byte_limit=output_byte_limit,
            )
        except OSError as exc:
            raise RequestError.internal_error({"command": command, "error": str(exc)}) from exc
        self.events.on_terminal_started(term.id, term.display)
        return CreateTerminalResponse(terminal_id=term.id)

    def _term(self, terminal_id: str) -> None:
        if terminal_id not in self.terminals:
            raise RequestError.invalid_params({"terminalId": f"unknown terminal {terminal_id}"})

    async def terminal_output(
        self,
        session_id: str,
        terminal_id: str,
        **_: Any,
    ) -> TerminalOutputResponse:
        self._require("terminal", "terminal/output")
        self._term(terminal_id)
        term = self.terminals.get(terminal_id)
        status = None
        if term.exit_code is not None and (term.reader is None or term.reader.done()):
            status = TerminalExitStatus(exit_code=term.exit_code)
        return TerminalOutputResponse(
            output=term.text(), truncated=term.truncated, exit_status=status
        )

    async def wait_for_terminal_exit(
        self,
        session_id: str,
        terminal_id: str,
        **_: Any,
    ) -> WaitForTerminalExitResponse:
        self._require("terminal", "terminal/wait_for_exit")
        self._term(terminal_id)
        term = await self.terminals.wait(terminal_id)
        return WaitForTerminalExitResponse(exit_code=term.exit_code)

    async def kill_terminal(
        self,
        session_id: str,
        terminal_id: str,
        **_: Any,
    ) -> KillTerminalResponse:
        self._require("terminal", "terminal/kill")
        self._term(terminal_id)
        await self.terminals.kill(terminal_id)
        return KillTerminalResponse()

    async def release_terminal(
        self,
        session_id: str,
        terminal_id: str,
        **_: Any,
    ) -> ReleaseTerminalResponse:
        self._require("terminal", "terminal/release")
        try:
            await self.terminals.release(terminal_id)
        except TerminalError:
            raise RequestError.invalid_params({"terminalId": terminal_id}) from None
        return ReleaseTerminalResponse()

    # ------------------------------------------------------------ ext
    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        pass
