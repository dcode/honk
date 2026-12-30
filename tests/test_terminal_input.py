"""Raw terminal input: legacy mouse reports and bytes that aren't UTF-8."""

from __future__ import annotations

import asyncio
import os
import select
import shlex
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from textual import events
from textual._xterm_parser import XTermParser

from honk.tui.terminal_input import InputDecoder, tolerant_input
from tests.conftest import FAKE_AGENT
from tests.test_app import make_app

if sys.platform == "win32":
    pytest.skip("Textual reads console events, not bytes, on Windows", allow_module_level=True)

import fcntl
import pty
import termios

from textual.drivers import linux_driver, linux_inline_driver

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from honk.config import Config

UTF8 = "naïve 🪿 "
SGR_MOUSE = b"\x1b[?1006h"


def legacy_click(column: int, row: int) -> bytes:
    """Press and release as a terminal without mode 1006 sends them: raw bytes, each + 32."""
    return b"".join(b"\x1b[M" + bytes([b + 32, column + 32, row + 32]) for b in (0, 3))


class Terminal:
    """The terminal's end of a PTY running honk."""

    def __init__(self, fd: int, proc: subprocess.Popen[bytes]) -> None:
        self.fd = fd
        self.proc = proc
        self.output = b""

    def send(self, data: bytes) -> None:
        self.output = b""
        os.write(self.fd, data)

    def wait_for(self, expected: bytes, timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while expected not in self.output:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                pytest.fail(f"no {expected!r} within {timeout}s, got {self.output[-2000:]!r}")
            try:
                self.output += os.read(self.fd, 65536)
            except OSError:  # Linux: the other end closed
                pytest.fail(f"honk exited: {self.output.decode(errors='replace')[-2000:]}")


@contextmanager
def honk_on_a_pty(workspace: Path, *args: str) -> Generator[Terminal]:
    ours, theirs = pty.openpty()
    fcntl.ioctl(ours, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
    agent = shlex.join([sys.executable, str(FAKE_AGENT)])
    env = {k: v for k, v in os.environ.items() if k not in {"COLUMNS", "LINES"}}
    env |= {"HOME": str(workspace.parent), "TERM": "xterm-256color"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "honk", "--no-ide", "--agent", agent, *args],
        stdin=theirs,
        stdout=theirs,
        stderr=theirs,
        cwd=workspace,
        env=env,
        start_new_session=True,
    )
    os.close(theirs)
    try:
        yield Terminal(ours, proc)
    finally:
        proc.kill()
        proc.wait()
        os.close(ours)


@pytest.mark.parametrize("args", [(), ("--inline",)], ids=["fullscreen", "inline"])
def test_mouse_survives_a_terminal_reconnect(workspace: Path, args: tuple[str, ...]) -> None:
    """VS Code replays the screen on reconnect with mouse tracking on but SGR encoding off."""
    with honk_on_a_pty(workspace, *args) as terminal:
        terminal.wait_for(b"Connected to")
        # From column 96 a coordinate is a byte over 0x7F, which isn't valid UTF-8.
        for column in (120, 20):
            terminal.send(legacy_click(column, 5))
            terminal.wait_for(SGR_MOUSE)  # honk asks for the encoding it can read again
        terminal.send(b"\x04")  # Ctrl+D: keys still work, and nothing was typed in the prompt
        terminal.wait_for(b"Quit honk?")
        assert terminal.proc.poll() is None


async def test_mode_is_requested_from_the_app_not_the_input_thread(
    config: Config, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[tuple[str, int]] = []
    app = make_app(config, workspace)
    async with app.run_test() as pilot:
        assert app._driver is not None  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(
            app._driver,  # pyright: ignore[reportPrivateUsage]
            "write",
            lambda data: written.append((data, threading.get_ident())),  # pyright: ignore
        )
        await asyncio.to_thread(app.legacy_mouse_seen)
        await pilot.pause()
    assert (SGR_MOUSE.decode(), threading.get_ident()) in written


def typed(*reads: bytes) -> tuple[str, int]:
    """What Textual's parser makes of *reads*: the characters typed, and reports noticed."""
    seen: list[None] = []
    decoder = InputDecoder(lambda: seen.append(None))
    parser = XTermParser()
    text = ""
    for data in reads:
        if decoded := decoder.decode(data):
            for event in parser.feed(decoded):
                assert isinstance(event, events.Key)
                text += event.character or ""
    return text, len(seen)


@pytest.mark.parametrize("column", [20, 120, 162])  # 162 + row 96: bytes that are valid UTF-8
def test_legacy_reports_are_dropped_wherever_reads_split_them(column: int) -> None:
    data = UTF8.encode() + legacy_click(column, 96) + UTF8.encode()
    assert typed(data) == (UTF8 * 2, 2)
    for i in range(len(data)):
        assert typed(data[:i], data[i:]) == (UTF8 * 2, 2), f"split at {i}"
    assert typed(*(bytes([b]) for b in data)) == (UTF8 * 2, 2)


def test_other_bytes_that_are_not_utf8_are_replaced() -> None:
    assert typed(b"caf\xe9 ", b"ok") == ("caf\N{REPLACEMENT CHARACTER} ok", 0)
    decoder = InputDecoder(lambda: None)
    assert decoder.decode("🪿".encode()[:2]) == ""
    assert decoder.decode(b"", final=True) == "\N{REPLACEMENT CHARACTER}"


def test_textual_is_only_patched_while_running(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "getincrementaldecoder"
    drivers = [vars(linux_driver), vars(linux_inline_driver)]
    originals = [driver[name] for driver in drivers]
    with tolerant_input(lambda: None):
        assert all(isinstance(driver[name]("utf-8")(), InputDecoder) for driver in drivers)
    assert [driver[name] for driver in drivers] == originals

    # A Textual that no longer decodes this way must not stop honk from starting.
    monkeypatch.delattr(linux_driver, name)
    with tolerant_input(lambda: None):
        assert name not in drivers[0]
