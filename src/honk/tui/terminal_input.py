"""Keep reading the terminal when it stops encoding mouse reports the way honk asked.

Textual asks for SGR mouse reports, which are plain ASCII. A terminal that forgets that mode but
keeps tracking the mouse goes back to the legacy X10 report: ``ESC [ M`` and three raw bytes, each
a value + 32. VS Code does this whenever it reconnects a window, because the xterm.js serializer
it restores the screen with leaves the encoding out (xtermjs/xterm.js#6333). From column 96 on,
those bytes aren't valid UTF-8, and Textual's strict decoder takes the app down with it
(Textualize/textual#6456).
"""

# TODO(dcode): Remove this module, its use in cli.py and HonkApp.legacy_mouse_seen once both are
# fixed: Textual's release is our minimum version, and VS Code ships the xterm.js fix.
# https://github.com/Textualize/textual/issues/6456
# https://github.com/xtermjs/xterm.js/issues/6333

from __future__ import annotations

import codecs
import sys
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

SGR_MOUSE = "\x1b[?1006h"
"""Ask the terminal for SGR mouse reports."""

_LEGACY_REPORT = b"\x1b[M"
_PAYLOAD_BYTES = 3
_DECODER_FACTORY = "getincrementaldecoder"


class InputDecoder:
    """An incremental UTF-8 decoder that accepts legacy mouse reports and never raises.

    A report's three raw bytes come out as one character each, so Textual's parser sees a whole
    report and drops it. *on_legacy_mouse* is called for each one, on the thread that is reading.
    Any other byte that isn't UTF-8 becomes U+FFFD.
    """

    def __init__(self, on_legacy_mouse: Callable[[], object]) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")
        self._on_legacy_mouse = on_legacy_mouse
        self._tail = b""
        """The last bytes decoded, since a report can be split across reads."""
        self._payload_left = 0

    def decode(self, data: bytes, final: bool = False) -> str:
        text: list[str] = []
        while data:
            if self._payload_left:
                payload, data = data[: self._payload_left], data[self._payload_left :]
                self._payload_left -= len(payload)
                text.append(payload.decode("latin-1"))
                continue
            window = self._tail + data
            if (start := window.find(_LEGACY_REPORT)) < 0:
                self._tail = window[1 - len(_LEGACY_REPORT) :]
                text.append(self._utf8.decode(data))
                break
            end = start + len(_LEGACY_REPORT) - len(self._tail)
            text.append(self._utf8.decode(data[:end]))
            data = data[end:]
            self._tail = b""
            self._payload_left = _PAYLOAD_BYTES
            self._on_legacy_mouse()
        text.append(self._utf8.decode(b"", final))
        return "".join(text)


@contextmanager
def tolerant_input(on_legacy_mouse: Callable[[], object]) -> Generator[None]:
    """Have Textual's drivers read the terminal through `InputDecoder`.

    Textual has no hook for this. Both POSIX drivers look the decoder up in their module when
    they start reading, so replacing that name is the smallest change that covers them; the
    alternative is a copy of the whole input loop. If a future Textual reads input some other
    way, this does nothing. Windows reads console events, not bytes.
    """
    if sys.platform == "win32":
        yield
        return
    from textual.drivers import linux_driver, linux_inline_driver  # noqa: PLC0415 - POSIX only

    def factory(_encoding: str) -> Callable[[], InputDecoder]:
        return partial(InputDecoder, on_legacy_mouse)

    originals = {
        module: getattr(module, _DECODER_FACTORY)
        for module in (linux_driver, linux_inline_driver)
        if hasattr(module, _DECODER_FACTORY)
    }
    for module in originals:
        setattr(module, _DECODER_FACTORY, factory)
    try:
        yield
    finally:
        for module, original in originals.items():
            setattr(module, _DECODER_FACTORY, original)
