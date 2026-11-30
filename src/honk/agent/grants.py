"""Standing Grants (#10, ADR-0002).

A Standing Grant records a user's "Always" decision for one tool. It is:

* keyed strictly on ``(kind, name)``. A tool call without ``name`` can't be granted,
  because a title is free text the agent can vary;
* scoped: file-tool grants (``read``/``edit``/``delete``/``move``/``search``) cover
  only the directories of the locations they were granted for, and need
  ``locations``; ``execute`` grants last only until the end of the current Turn;
  other kinds last for the session;
* inspectable and revocable (``/permissions``), and never persisted to disk.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from acp.schema import ToolCallUpdate

FILE_KINDS = frozenset({"read", "edit", "delete", "move", "search"})
TURN_KINDS = frozenset({"execute"})


def _resolved_locations(tool_call: ToolCallUpdate, cwd: Path) -> list[Path]:
    out: list[Path] = []
    for loc in tool_call.locations or []:
        p = Path(loc.path).expanduser()
        out.append((p if p.is_absolute() else cwd / p).resolve())
    return out


@dataclass(frozen=True, slots=True)
class StandingGrant:
    kind: str
    name: str
    dirs: tuple[Path, ...] = ()
    """Directory subtrees covered (file kinds only)."""

    @property
    def turn_scoped(self) -> bool:
        return self.kind in TURN_KINDS

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def scope(self) -> str:
        if self.dirs:
            return "in " + ", ".join(str(d) for d in self.dirs)
        return "until this Turn ends" if self.turn_scoped else "this session"

    def matches(self, tool_call: ToolCallUpdate, cwd: Path) -> bool:
        if (tool_call.kind or "other", tool_call.name) != (self.kind, self.name):
            return False
        if self.kind not in FILE_KINDS:
            return True
        locations = _resolved_locations(tool_call, cwd)
        return bool(locations) and all(
            any(loc.is_relative_to(d) for d in self.dirs) for loc in locations
        )


def grant_for(tool_call: ToolCallUpdate, cwd: Path) -> StandingGrant | None:
    """The grant "Always" would create for this call, or None if it can't be granted."""
    kind, name = tool_call.kind or "other", tool_call.name
    if not name:
        return None
    if kind in FILE_KINDS:
        locations = _resolved_locations(tool_call, cwd)
        if not locations:
            return None
        dirs = tuple(sorted({loc.parent for loc in locations}))
        return StandingGrant(kind, name, dirs)
    return StandingGrant(kind, name)


class GrantStore:
    def __init__(self) -> None:
        self._grants: list[StandingGrant] = []

    def __len__(self) -> int:
        return len(self._grants)

    def __iter__(self):  # noqa: ANN204
        return iter(list(self._grants))

    def add(self, grant: StandingGrant) -> None:
        # Widen an existing grant for the same tool rather than listing it twice.
        for i, existing in enumerate(self._grants):
            if existing.key == grant.key:
                dirs = tuple(sorted(set(existing.dirs) | set(grant.dirs)))
                self._grants[i] = StandingGrant(grant.kind, grant.name, dirs)
                return
        self._grants.append(grant)

    def find(self, tool_call: ToolCallUpdate, cwd: Path) -> StandingGrant | None:
        return next((g for g in self._grants if g.matches(tool_call, cwd)), None)

    def end_turn(self) -> list[StandingGrant]:
        expired = [g for g in self._grants if g.turn_scoped]
        self._grants = [g for g in self._grants if not g.turn_scoped]
        return expired

    def revoke(self, selector: str) -> list[StandingGrant]:
        """Revoke by 1-based index, ``name``, ``kind:name`` or ``all``."""
        if selector == "all":
            removed, self._grants = self._grants, []
            return removed
        if selector.isdigit():
            idx = int(selector) - 1
            if 0 <= idx < len(self._grants):
                return [self._grants.pop(idx)]
            return []
        removed = [g for g in self._grants if selector in (g.name, g.key)]
        self._grants = [g for g in self._grants if g not in removed]
        return removed
