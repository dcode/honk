"""Show up as "🪿 honk", not "python", in terminal tabs and process lists."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

from setproctitle import setproctitle

if TYPE_CHECKING:
    from collections.abc import Generator

# No-break space: VS Code cuts a process name at the first ordinary space.
TITLE = "🪿\N{NO-BREAK SPACE}honk"

_PUSH_TITLE = "\x1b[22;2t"
_POP_TITLE = "\x1b[23;2t"


@contextmanager
def terminal_title() -> Generator[None]:
    """Name the process, and the terminal's title until exit.

    VS Code tabs show the foreground *process* name by default. On Linux it reads that from
    ``argv[0]``, which can be rewritten; on macOS it is the executable's name, which can't.
    Other terminals (and VS Code with ``${sequence}`` in ``terminal.integrated.tabs.title``)
    show the title set by the escape sequence.
    """
    setproctitle(TITLE)
    out = sys.__stderr__  # where Textual draws
    if out is None or not out.isatty():
        yield
        return
    out.write(f"{_PUSH_TITLE}\x1b]2;{TITLE}\x07")
    out.flush()
    try:
        yield
    finally:
        out.write(_POP_TITLE)
        out.flush()
