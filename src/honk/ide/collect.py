from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from honk.ide import git, vscode
from honk.ide.base import EditorSnapshot

if TYPE_CHECKING:
    from pathlib import Path

    from honk.config import IdeConfig
    from honk.environment import TerminalEnv


async def collect_context(cwd: Path, cfg: IdeConfig, term: TerminalEnv) -> EditorSnapshot:
    """Best-effort workspace snapshot. Never raises."""
    snap: EditorSnapshot | None = None
    want_vscode = cfg.mode == "vscode" or (cfg.mode == "auto" and term.is_editor_terminal)
    if want_vscode:
        try:
            snap = await asyncio.to_thread(vscode.snapshot, cwd, cfg.storage_dir)
        except Exception as exc:
            snap = EditorSnapshot(source="vscode", detail=f"error: {exc}")
    try:
        modified = await git.modified_files(cwd)
    except Exception:
        modified = []
    if snap is None:
        return EditorSnapshot(source="git" if modified else "none", modified=modified)
    return replace(snap, modified=modified)


async def open_in_editor(term: TerminalEnv, path: Path, line: int | None = None) -> bool:
    """Ask the hosting editor to open *path* (``code -r -g path:line``)."""
    if term.editor_cli is None:
        return False
    target = f"{path}:{line}" if line else str(path)
    try:
        proc = await asyncio.create_subprocess_exec(
            term.editor_cli,
            "-r",
            "-g",
            target,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return await asyncio.wait_for(proc.wait(), 10) == 0
    except (OSError, TimeoutError):
        return False
