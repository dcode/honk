"""Large pastes shown as ``[Pasted Text #1, 12 Lines]`` in the prompt, expanded on send."""

from __future__ import annotations

import re

MAX_INLINE_LINES = 2
MAX_INLINE_CHARS = 800

_PLACEHOLDER = re.compile(r"\[Pasted Text #\d+, \d+ Lines?\]")


def count_lines(text: str) -> int:
    return text.count("\n") + (not text.endswith("\n"))


class PasteStore:
    """The full text behind each placeholder.

    Entries are kept for the life of the prompt, so a placeholder brought back by undo,
    prompt history or a cancelled send still expands.
    """

    def __init__(self) -> None:
        self._texts: dict[str, str] = {}

    def collapse(self, text: str) -> str:
        """What to insert for a paste: *text* itself if small, else a new placeholder."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")  # terminals send CR
        lines = count_lines(text)
        if lines <= MAX_INLINE_LINES and len(text) <= MAX_INLINE_CHARS:
            return text
        unit = "Line" if lines == 1 else "Lines"
        placeholder = f"[Pasted Text #{len(self._texts) + 1}, {lines} {unit}]"
        self._texts[placeholder] = text
        return placeholder

    def expand(self, text: str) -> str:
        """Replace known placeholders. Single pass: pasted text is never itself expanded."""
        return _PLACEHOLDER.sub(lambda m: self._texts.get(m[0], m[0]), text)

    def spans(self, line: str) -> list[tuple[int, int]]:
        """Column ranges of the known placeholders in *line*."""
        return [m.span() for m in _PLACEHOLDER.finditer(line) if m[0] in self._texts]
