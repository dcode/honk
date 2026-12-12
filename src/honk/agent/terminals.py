"""Client-side implementation of the ACP ``terminal/*`` methods.

The agent asks us to run a command; we run it locally, buffer its combined
output (truncated from the front past ``output_byte_limit``, at most 1 MB), and report status.

Commands are always executed directly (``create_subprocess_exec``), never through a
shell (#12): what the user approved is the program and its arguments, so no shell
syntax can add a second command. An agent that sends a whole command line with no
``args`` gets it split into words by :func:`command_argv`, which refuses anything a
shell would have treated specially rather than run it with different meaning.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

OUTPUT_LIMIT_MAX = 1_000_000
"""Most output bytes honk buffers per terminal, whatever the agent asks for (#9)."""

WINDOWS = sys.platform == "win32"

# Always special to a POSIX shell, even inside double quotes.
POSIX_EXPANSION = frozenset("$`")
# Special when unquoted: operators, redirections, grouping, globs, line breaks.
POSIX_SPECIAL = POSIX_EXPANSION | frozenset("|&;<>()*?[")
# Special at the start of an unquoted word: home directory, comment.
POSIX_WORD_START = frozenset("~#")
# cmd.exe operators, escapes and variable expansion, plus quotes (Windows quoting
# rules differ per program, so a quoted line is refused rather than guessed at), plus
# PowerShell's statement separator, variables and escape character (`;`, `$`, backtick),
# since agents on Windows often write PowerShell.
WINDOWS_SPECIAL = frozenset("&|<>^%!()\"';$`")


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


class ShellSyntaxError(ValueError):
    """A command line that only a shell could run as intended."""


def _posix_shell_char(line: str) -> str | None:
    """The first character a POSIX shell would interpret, outside single quotes."""
    quote: str | None = None
    escaped = False
    word_start = True
    for ch in line:
        at_start, word_start = word_start, False
        if escaped:
            escaped = False
        elif quote == "'":
            quote = None if ch == "'" else quote
        elif ch == "\\":
            escaped = True
        elif quote == '"':
            if ch in POSIX_EXPANSION:
                return ch
            quote = None if ch == '"' else quote
        elif ch in "'\"":
            quote = ch
        elif ch in POSIX_SPECIAL or (at_start and ch in POSIX_WORD_START):
            return ch
        elif ch in " \t":
            word_start = True
    return None


def command_argv(command: str, args: list[str] | None, *, windows: bool = WINDOWS) -> list[str]:
    """The exact argv honk will execute for a ``terminal/create`` request.

    With ``args``, or when ``command`` is a single word or names an existing program,
    that is ``[command, *args]``. Otherwise the agent sent a whole command line: it is
    split into words (POSIX ``shlex`` rules; plain whitespace on Windows), and refused
    with :class:`ShellSyntaxError` if it uses anything only a shell provides (pipes,
    ``;``/``&&``, redirections, ``$``/backtick expansion, globs, ``~``, a leading
    ``NAME=value``), since running it without a shell would do something else.
    """
    if args or len(command.split()) <= 1 or shutil.which(command):
        return [command, *(args or [])]
    if "\n" in command or "\r" in command:
        bad: str | None = "\n"
    elif windows:
        bad = next((ch for ch in command if ch in WINDOWS_SPECIAL), None)
    else:
        bad = _posix_shell_char(command)
    if bad is not None:
        raise ShellSyntaxError(
            f"command {command!r} uses shell syntax ({bad!r}) but honk runs commands without "
            "a shell: send the program as `command` and its arguments as `args`"
        )
    try:
        argv = command.split() if windows else shlex.split(command)
    except ValueError as exc:  # e.g. an unterminated quote
        raise ShellSyntaxError(f"cannot split command {command!r}: {exc}") from None
    if "=" in argv[0] and argv[0].split("=", 1)[0].isidentifier():
        raise ShellSyntaxError(
            f"command {command!r} starts with a variable assignment: pass it in `env`"
        )
    return argv


def clamp_output_limit(requested: int | None) -> int:
    """The agent's ``output_byte_limit``, capped at :data:`OUTPUT_LIMIT_MAX` (#9, VULN-07).

    Missing, zero or negative means the cap too.
    """
    if requested is None or requested <= 0:
        return OUTPUT_LIMIT_MAX
    return min(requested, OUTPUT_LIMIT_MAX)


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
        # Never a shell (#12): split command lines with command_argv() first.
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
            byte_limit=clamp_output_limit(output_byte_limit),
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
