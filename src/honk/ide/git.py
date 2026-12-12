"""Git-derived workspace context: works anywhere, including plain SSH sessions."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

# Polling an untrusted checkout must never run a repo-configured fsmonitor hook, and must not
# contend with the user's own git operations on index.lock.
_HARDENED_FLAGS = ("-c", "core.fsmonitor=false", "--no-optional-locks")


async def _git(cwd: Path, *args: str, timeout: float = 3.0) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            git,
            *_HARDENED_FLAGS,
            *args,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    return out.decode("utf-8", "replace") if proc.returncode == 0 else None


async def repo_root(cwd: Path) -> Path | None:
    out = await _git(cwd, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if out and out.strip() else None


def parse_porcelain_z(out: str, root: Path) -> list[Path]:
    """Parse ``git status --porcelain=v1 -z`` output into absolute paths."""
    paths: list[Path] = []
    entries = iter(out.split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        status, name = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            next(entries, None)  # skip the rename/copy source
        if status.strip() == "D":
            continue
        paths.append(root / name)
    return paths


async def modified_files(cwd: Path, limit: int = 20) -> list[Path]:
    root = await repo_root(cwd)
    if root is None:
        return []
    out = await _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if not out:
        return []
    return parse_porcelain_z(out, root)[:limit]


def common_dir(cwd: Path, timeout: float = 3.0) -> Path | None:
    """The repository's git common directory (shared by worktrees; a submodule's real dir).

    Synchronous and hardened like :func:`_git`; meant to run once at session start.
    """
    git = shutil.which("git")
    if git is None:
        return None
    try:
        proc = subprocess.run(
            [git, *_HARDENED_FLAGS, "rev-parse", "--git-common-dir"],
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            cwd=cwd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode != 0 or not out:
        return None
    path = Path(out)
    return (path if path.is_absolute() else cwd / path).resolve()
