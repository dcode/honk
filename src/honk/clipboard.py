"""Put text on the user's clipboard by every route that applies.

The main route is the OSC 52 escape sequence, written by Textual's
``App.copy_to_clipboard``. The *terminal* acts on it, so it reaches the user's own
machine over SSH and from VS Code's integrated terminal. It can't be confirmed, and some
setups drop it: Apple Terminal doesn't support it, iTerm2 has it off by default, and tmux
ignores it from applications unless ``set-clipboard`` is ``on``. This module covers those
with helper commands that read the text on stdin.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from honk.environment import TerminalEnv

HELPER_TIMEOUT = 5.0


@dataclass(frozen=True, slots=True)
class Helper:
    argv: tuple[str, ...]
    encoding: str = "utf-8"


def _tmux_helpers() -> list[Helper]:
    # -w (tmux 3.2+) also forwards to the outer terminal's clipboard, hence over SSH.
    # Older versions reject it; the buffer alone still allows a tmux paste.
    return [Helper(("tmux", "load-buffer", "-w", "-")), Helper(("tmux", "load-buffer", "-"))]


def _native_helpers(term: TerminalEnv, env: Mapping[str, str]) -> list[Helper]:
    if term.is_ssh:
        return []  # they would set the remote machine's clipboard
    if term.os_name == "Darwin":
        return [Helper(("pbcopy",))]
    if term.os_name == "Windows" or term.is_wsl:
        return [Helper(("clip.exe",), encoding="utf-16-le")]
    helpers: list[Helper] = []
    if "WAYLAND_DISPLAY" in env:
        helpers.append(Helper(("wl-copy",)))
    if "DISPLAY" in env:
        helpers.append(Helper(("xclip", "-selection", "clipboard")))
        helpers.append(Helper(("xsel", "--clipboard", "--input")))
    return helpers


def helper_routes(
    term: TerminalEnv,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> list[list[Helper]]:
    """Independent routes to try; within a route, the first helper that works is enough."""
    env = os.environ if env is None else env
    routes = [_tmux_helpers() if term.in_tmux else [], _native_helpers(term, env)]
    installed = [[h for h in route if which(h.argv[0])] for route in routes]
    return [route for route in installed if route]


async def _run(helper: Helper, text: str) -> bool:
    env = dict(os.environ)
    if helper.argv[0] == "pbcopy":
        env["LC_CTYPE"] = "UTF-8"  # otherwise non-ASCII is garbled under LANG=C
    try:
        # Output goes to DEVNULL, not a pipe: wl-copy and xclip leave a child behind to
        # serve the selection, and it would hold a pipe open forever.
        proc = await asyncio.create_subprocess_exec(
            *helper.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        return False
    try:
        async with asyncio.timeout(HELPER_TIMEOUT):
            await proc.communicate(text.encode(helper.encoding, errors="replace"))
    except TimeoutError:
        return False
    finally:
        if proc.returncode is None:  # timed out, or superseded by a newer copy
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
    return proc.returncode == 0


async def copy_with_helpers(text: str, routes: list[list[Helper]]) -> None:
    """Best effort: a missing or failing helper is not an error, OSC 52 may have worked."""
    for route in routes:
        for helper in route:
            if await _run(helper, text):
                break
