"""Bounded text reads for ``fs/read_text_file`` (#9, VULN-07).

The agent chooses the path and the line range, so a read must neither hang (a FIFO
blocks on open until a writer appears; a device can stream forever) nor exhaust memory
(a multi-gigabyte log, or one enormous line). :func:`read_text_slice` reads only
regular files, streams the requested ``line``/``limit`` range a bounded chunk at a
time, and gives up once the slice passes :data:`READ_LIMIT_BYTES`.
"""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

READ_LIMIT_BYTES = 1_000_000
"""Most UTF-8 bytes one ``fs/read_text_file`` response may carry."""

CHUNK_CHARS = 64 * 1024
"""Longest piece of a line read at once, so one huge line can't fill memory."""

# Open flags: never block on a FIFO swapped in after the stat (POSIX), and no newline
# translation by the OS (Windows): `_pieces` finds every line ending itself and returns
# it as "\n". Both flags are no-ops for a regular file.
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)


class NotRegularFileError(ValueError):
    """The path exists but is a directory, FIFO, socket or device."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"not a regular file ({kind})")
        self.kind = kind


class SliceTooLargeError(ValueError):
    """The requested slice is over :data:`READ_LIMIT_BYTES`; the message says how to page."""


def file_kind(mode: int) -> str:
    if stat.S_ISREG(mode):
        return "regular file"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISFIFO(mode):
        return "FIFO"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "device"
    return "special file"


def _require_regular(mode: int) -> None:
    if not stat.S_ISREG(mode):
        raise NotRegularFileError(file_kind(mode))


def _pieces(text: TextIO) -> Iterator[tuple[str, bool]]:
    """``(piece, ends_line)`` pairs: each line in pieces of at most :data:`CHUNK_CHARS`.

    Lines end at ``\\n``, ``\\r\\n`` or ``\\r``, and every ending is returned as ``\\n``,
    as ``Path.read_text`` (universal newlines) did before streaming. A size-limited
    ``readline`` can split ``\\r\\n`` in two, so a piece ending in ``\\r`` takes a
    following lone ``\\n`` with it.
    """
    pending = ""
    while piece := pending or text.readline(CHUNK_CHARS):
        pending = ""
        if piece.endswith("\r"):
            pending = text.readline(CHUNK_CHARS)
            pending = pending.removeprefix("\n")
            yield piece[:-1] + "\n", True
        elif piece.endswith("\r\n"):
            yield piece[:-2] + "\n", True
        else:
            yield piece, piece.endswith("\n")


def _too_large(first: int, reached: int, max_bytes: int) -> SliceTooLargeError:
    cap = f"{max_bytes:,} bytes"
    if reached == first:
        return SliceTooLargeError(
            f"line {first} alone is longer than {cap}, the most fs/read_text_file returns"
        )
    return SliceTooLargeError(
        f"the requested content from line {first} is larger than {cap}, the most "
        f"fs/read_text_file returns: read it in pages with `line` and `limit`, e.g. "
        f"line={first}, limit={reached - first}, then continue from line {reached}"
    )


def read_text_slice(
    path: Path,
    line: int | None = None,
    limit: int | None = None,
    *,
    max_bytes: int = READ_LIMIT_BYTES,
) -> str:
    """Lines ``line`` (1-based) to ``line + limit - 1`` of *path*, decoded as UTF-8.

    Undecodable bytes become U+FFFD. Raises :class:`FileNotFoundError` (or another
    :class:`OSError`), :class:`NotRegularFileError` without opening a non-regular file,
    and :class:`SliceTooLargeError` once the slice passes *max_bytes* UTF-8 bytes; at
    most about *max_bytes* plus one chunk is ever held in memory.
    """
    _require_regular(path.stat().st_mode)  # stat, never open, a FIFO or device
    fd = os.open(path, _OPEN_FLAGS)
    with open(fd, encoding="utf-8", errors="replace", newline="") as text:  # noqa: PTH123
        _require_regular(os.fstat(fd).st_mode)  # swapped since the stat?
        first = max(line or 1, 1)
        current = 1  # line number of the next piece
        out: list[str] = []
        size = 0
        for piece, ends_line in _pieces(text):
            if limit is not None and current >= first + limit:
                break
            if current >= first:
                size += len(piece.encode("utf-8"))
                if size > max_bytes:
                    raise _too_large(first, current, max_bytes)
                out.append(piece)
            current += ends_line
        return "".join(out)
