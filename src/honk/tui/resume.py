"""Picking up a past conversation (#33): what to start with, and how a session is listed.

``honk --continue`` resumes the workspace's newest session, ``honk --resume <id>`` a given
one, and a bare ``honk --resume`` or ``/load`` opens a picker. The agent keeps the
history: honk lists it with ``session/list`` and brings it back with ``session/load``,
which replays it into the transcript.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from honk.agent.options import Choice

if TYPE_CHECKING:
    from collections.abc import Sequence

    from honk.agent.session import PastSession


@dataclass(frozen=True, slots=True)
class Startup:
    """How the first session of a honk run starts, from the command line."""

    resume: str | None = None
    """A session id to resume; ``""`` to pick one; ``None`` for a new session."""
    continue_last: bool = False
    """Resume the newest session in the workspace (``--continue``)."""
    model: str | None = None
    provider: str | None = None
    """Switch the first session to these, checked against the agent's choices (#31, #32)."""


def ago(when: datetime | None, now: datetime) -> str:
    """A short, human age: "just now", "5 min ago", "3 h ago", "yesterday", or a date."""
    if when is None:
        return "unknown time"
    seconds = (now - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    if seconds < 2 * 86400:
        return "yesterday"
    return when.astimezone().strftime("%Y-%m-%d")


def session_choices(sessions: Sequence[PastSession], now: datetime | None = None) -> list[Choice]:
    """Picker entries: the title (or last message), then age, size and model."""
    now = now or datetime.now(UTC)
    out: list[Choice] = []
    for s in sessions:
        details = [ago(s.updated_at, now)]
        if s.messages is not None:
            details.append(f"{s.messages} message{'s' if s.messages != 1 else ''}")
        if s.model:
            details.append(f"{s.provider}/{s.model}" if s.provider else s.model)
        label = " ".join(s.label.split())  # one line, whatever the snippet holds
        if len(label) > 60:
            label = label[:59] + "…"
        out.append(Choice(s.session_id, label, None, " · ".join(details)))
    return out
