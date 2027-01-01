"""Goose's own log: the only place it says it is waiting out a provider limit (#52).

When the LLM provider answers a model call with a 429, goose sleeps for the response's
``Retry-After`` (capped at an hour) before each of three retries. Meanwhile it sends nothing
over ACP and writes nothing to stderr, so a used-up daily quota looks like a turn that is still
working. It does log a warning first, as JSON with the session id, in a file honk can find if
goose runs on this machine as this user. An agent that isn't goose, or runs in a container or on
another host, has no such file here, and nothing is ever found. Nor is it with ``RUST_LOG``
set to ``warn`` or less: goose then logs no session ids, or not even the warning.

Read from goose 1.61.1's source (unchanged in 1.64.0): ``oi-kit-provider-types/src/retry.rs``,
``goose/src/logging.rs`` and ``goose/src/config/paths.rs``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

POLL_SECONDS = 1.0
MAX_WAIT_SECONDS = 120.0
"""Per-minute limits reset within a minute, so a longer wait is for a daily or similar quota."""

# ProviderError::RateLimitExceeded as Rust's {:?} prints it. Delays under a second print as
# "500ms" and don't match; neither does "retry_delay: None", where goose backs off for seconds.
_RETRY = re.compile(
    r"[\w ,]*\bretrying \(\d+/\d+\): RateLimitExceeded \{ "
    r'details: "(?P<details>(?:[^"\\]|\\.)*)", '
    r"retry_delay: Some\((?P<seconds>\d+(?:\.\d+)?)s\) \}"
)


@dataclass(frozen=True, slots=True)
class ProviderWait:
    """Goose is about to sleep this long before it retries a model call."""

    seconds: float
    details: str
    """The provider's own error message."""


class _Fields(BaseModel):
    message: str = ""


class _Span(BaseModel):
    session_id: str | None = Field(default=None, alias="session.id")


class _Record(BaseModel):
    """The parts of a goose log line read here."""

    fields: _Fields
    span: _Span = _Span()
    spans: list[_Span] = []


def cli_log_dir(env: Mapping[str, str], *, windows: bool = os.name == "nt") -> Path:
    """Where a goose started with *env* keeps its logs, one folder per start date."""
    root = Path(env.get("GOOSE_PATH_ROOT", ""))
    if root.is_absolute():
        state = root / "state"
    elif windows:
        roaming = env.get("APPDATA") or Path.home() / "AppData" / "Roaming"
        state = Path(roaming) / "Block" / "goose" / "data"
    else:
        xdg = Path(env.get("XDG_STATE_HOME", ""))
        home = Path(env.get("HOME") or Path.home())
        state = (xdg if xdg.is_absolute() else home / ".local" / "state") / "goose"
    return state / "logs" / "cli"


def parse_wait(line: bytes, session_id: str) -> ProviderWait | None:
    """The wait a goose log line announces for *session_id*, if that is what it says."""
    if b"RateLimitExceeded" not in line:
        return None
    try:
        record = _Record.model_validate_json(line)
    except ValidationError:
        return None
    match = _RETRY.fullmatch(record.fields.message)
    if match is None or session_id not in {s.session_id for s in (record.span, *record.spans)}:
        return None
    # Undo Rust's escaping of quotes and line breaks; \u{1b} and the like stay as they are.
    details = re.sub(
        r"\\(.)",
        lambda m: {"n": " ", "r": " ", "t": " "}.get(m[1], m[1] if m[1] in "\"'\\" else m[0]),
        match["details"],
    )
    return ProviderWait(float(match["seconds"]), details)


class GooseLog:
    """Follows the logs of goose processes started around *started*, for one Turn.

    Goose doesn't put its pid in the file name, so every file of that day is followed and the
    session id picks out the lines that matter.
    """

    def __init__(self, env: Mapping[str, str], started: datetime) -> None:
        base = cli_log_dir(env)
        # Goose names the folder after its own start date, which may be just past midnight.
        self._folders = [base / f"{started + timedelta(days=d):%Y-%m-%d}" for d in (0, 1)]
        self._read_to: dict[Path, int] = {}

    def _files(self) -> Iterator[Path]:
        for folder in self._folders:
            yield from folder.glob("*.log")

    def skip_to_end(self) -> None:
        """Ignore everything logged so far."""
        for path in self._files():
            with contextlib.suppress(OSError):
                self._read_to[path] = path.stat().st_size

    def _new_lines(self) -> Iterator[bytes]:
        for path in self._files():
            start = self._read_to.get(path, 0)
            try:
                with path.open("rb") as log:
                    log.seek(start)
                    data = log.read()
            except OSError:
                continue
            complete = data.rfind(b"\n") + 1  # goose may be in the middle of a line
            self._read_to[path] = start + complete
            yield from data[:complete].splitlines()

    def _find_long_wait(self, session_id: str) -> ProviderWait | None:
        waits = (parse_wait(line, session_id) for line in self._new_lines())
        return next((w for w in waits if w is not None and w.seconds > MAX_WAIT_SECONDS), None)

    async def long_wait(self, session_id: str) -> ProviderWait:
        """Return once goose logs that *session_id* will wait longer than MAX_WAIT_SECONDS."""
        while True:
            found = await asyncio.to_thread(self._find_long_wait, session_id)
            if found is not None:
                return found
            await asyncio.sleep(POLL_SECONDS)
