"""Client-side implementation of the ACP ``terminal/*`` methods.

The agent asks us to run a command; we run it locally, buffer its combined
output (truncated from the front past ``output_byte_limit``), and report status.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

DEFAULT_OUTPUT_LIMIT = 1_000_000


@dataclass(slots=True)
class ManagedTerminal:
    id: str
    command: str
    args: list[str]
    process: asyncio.subprocess.Process
    byte_limit: int
    buffer: bytearray = field(default_factory=bytearray)
    truncated: bool = False
    reader: asyncio.Task[None] | None = None

    @property
    def display(self) -> str:
        return " ".join([self.command, *self.args])

    @property
    def exit_code(self) -> int | None:
        return self.process.returncode

    def append(self, chunk: bytes) -> None:
        self.buffer.extend(chunk)
        overflow = len(self.buffer) - self.byte_limit
        if overflow > 0:
            del self.buffer[:overflow]
            # Do not start mid UTF-8 sequence: drop continuation bytes.
            while self.buffer and (self.buffer[0] & 0xC0) == 0x80:
                del self.buffer[0]
            self.truncated = True

    def text(self) -> str:
        return self.buffer.decode("utf-8", "replace")


class TerminalError(Exception):
    pass


class TerminalManager:
    def __init__(self) -> None:
        self._terminals: dict[str, ManagedTerminal] = {}
        self._ids = itertools.count(1)

    def __contains__(self, terminal_id: str) -> bool:
        return terminal_id in self._terminals

    def get(self, terminal_id: str) -> ManagedTerminal:
        try:
            return self._terminals[terminal_id]
        except KeyError:
            raise TerminalError(f"unknown terminal {terminal_id!r}") from None

    async def create(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        output_byte_limit: int | None = None,
    ) -> ManagedTerminal:
        args = list(args or [])
        merged_env = {**os.environ, **(env or {})}
        pipe, devnull, stdout = (
            asyncio.subprocess.PIPE,
            asyncio.subprocess.DEVNULL,
            asyncio.subprocess.STDOUT,
        )
        # Agents sometimes send a whole shell line as `command` with no args.
        if not args and shutil.which(command) is None and any(c in command for c in " |&;<>"):
            process = await asyncio.create_subprocess_shell(
                command, cwd=cwd, env=merged_env, stdin=devnull, stdout=pipe, stderr=stdout
            )
        else:
            process = await asyncio.create_subprocess_exec(
                shutil.which(command) or command,
                *args,
                cwd=cwd,
                env=merged_env,
                stdin=devnull,
                stdout=pipe,
                stderr=stdout,
            )
        term = ManagedTerminal(
            id=f"term-{next(self._ids)}",
            command=command,
            args=args,
            process=process,
            byte_limit=output_byte_limit or DEFAULT_OUTPUT_LIMIT,
        )
        term.reader = asyncio.create_task(self._pump(term))
        self._terminals[term.id] = term
        return term

    @staticmethod
    async def _pump(term: ManagedTerminal) -> None:
        stream = term.process.stdout
        assert stream is not None  # noqa: S101
        while chunk := await stream.read(65536):
            term.append(chunk)
        await term.process.wait()

    async def wait(self, terminal_id: str) -> ManagedTerminal:
        term = self.get(terminal_id)
        if term.reader is not None:
            await term.reader
        return term

    async def kill(self, terminal_id: str) -> None:
        term = self.get(terminal_id)
        if term.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                term.process.kill()
        await self.wait(terminal_id)

    async def release(self, terminal_id: str) -> None:
        await self.kill(terminal_id)
        self._terminals.pop(terminal_id, None)

    async def close(self) -> None:
        for tid in list(self._terminals):
            await self.release(tid)
