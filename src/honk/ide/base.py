from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime


@dataclass(frozen=True, slots=True)
class OpenEditor:
    path: Path
    active: bool = False
    pinned: bool = True


@dataclass(frozen=True, slots=True)
class EditorSnapshot:
    """What we know about the user's editor/workspace right now."""

    source: str
    """Where the data came from: ``vscode``, ``git``, ``none``."""
    editors: list[OpenEditor] = field(default_factory=list[OpenEditor])
    modified: list[Path] = field(default_factory=list[Path])
    """Files with uncommitted changes (from git)."""
    captured_at: datetime | None = None
    """When the source data was last written (VS Code flushes state lazily)."""
    detail: str | None = None

    @property
    def active(self) -> Path | None:
        for ed in self.editors:
            if ed.active:
                return ed.path
        return None

    @property
    def open_paths(self) -> list[Path]:
        return [ed.path for ed in self.editors]

    def is_empty(self) -> bool:
        return not self.editors and not self.modified
