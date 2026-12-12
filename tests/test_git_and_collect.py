from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from honk.config import IdeConfig
from honk.environment import Host, TerminalEnv
from honk.ide import collect_context, open_in_editor
from honk.ide.git import common_dir, modified_files, parse_porcelain_z, repo_root

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def test_parse_porcelain_z() -> None:
    root = Path("/r")
    out = " M a.py\0?? new.txt\0R  dst.py\0src.py\0 D gone.py\0x\0"
    assert parse_porcelain_z(out, root) == [root / "a.py", root / "new.txt", root / "dst.py"]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()

    def git(*a: str) -> None:
        subprocess.run(["git", *a], cwd=r, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (r / "a.py").write_text("1\n")
    git("add", ".")
    git("commit", "-qm", "init")
    (r / "a.py").write_text("2\n")
    (r / "b.py").write_text("new\n")
    return r.resolve()


@needs_git
async def test_modified_files(repo: Path) -> None:
    assert await repo_root(repo) == repo
    assert set(await modified_files(repo)) == {repo / "a.py", repo / "b.py"}


async def test_not_a_repo(tmp_path: Path) -> None:
    assert await repo_root(tmp_path) is None
    assert await modified_files(tmp_path) == []


async def test_no_git_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("shutil.which", lambda _n="": None)
    assert await modified_files(tmp_path) == []


@needs_git
async def test_collect_git_only(repo: Path) -> None:
    term = TerminalEnv(host=Host.UNKNOWN, os_name="Linux")
    snap = await collect_context(repo, IdeConfig(), term)
    assert snap.source == "git"
    assert len(snap.modified) == 2


async def test_collect_none(tmp_path: Path) -> None:
    term = TerminalEnv(host=Host.UNKNOWN, os_name="Linux")
    snap = await collect_context(tmp_path, IdeConfig(), term)
    assert snap.source == "none"
    assert snap.is_empty()


async def test_collect_vscode_error_is_contained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object) -> None:
        raise RuntimeError("kaboom")

    monkeypatch.setattr("honk.ide.vscode.snapshot", boom)
    term = TerminalEnv(host=Host.VSCODE, os_name="Linux")
    snap = await collect_context(tmp_path, IdeConfig(), term)
    assert snap.source == "vscode"
    assert "kaboom" in (snap.detail or "")


async def test_collect_vscode_no_storage(tmp_path: Path) -> None:
    term = TerminalEnv(host=Host.UNKNOWN, os_name="Linux")
    cfg = IdeConfig(mode="vscode", storage_dir=tmp_path / "none")
    snap = await collect_context(tmp_path, cfg, term)
    assert snap.source == "none"


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script")
async def test_open_in_editor(tmp_path: Path) -> None:
    term = TerminalEnv(host=Host.VSCODE, os_name="Linux")
    assert not await open_in_editor(term, tmp_path / "x")
    log = tmp_path / "log"
    script = tmp_path / "fake-code"
    script.write_text(f'#!/bin/sh\necho "$@" > {log}\n')
    script.chmod(0o755)
    term = TerminalEnv(host=Host.VSCODE, os_name="Linux", editor_cli=str(script))
    assert await open_in_editor(term, tmp_path / "f.py", 12)
    assert log.read_text().strip() == f"-r -g {tmp_path / 'f.py'}:12"
    bad = TerminalEnv(host=Host.VSCODE, os_name="Linux", editor_cli=str(tmp_path / "missing"))
    assert not await open_in_editor(bad, tmp_path / "f.py")


async def test_git_invocations_are_hardened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    seen: dict[str, object] = {}
    real = asyncio.create_subprocess_exec

    async def spy(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        seen["args"] = args
        seen["env"] = kwargs["env"]
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    await repo_root(tmp_path)
    args = seen["args"]
    assert isinstance(args, tuple)
    assert args[1:4] == ("-c", "core.fsmonitor=false", "--no-optional-locks")
    assert seen["env"]["GIT_OPTIONAL_LOCKS"] == "0"  # type: ignore[index]


@needs_git
async def test_fsmonitor_hook_is_not_executed(repo: Path) -> None:
    marker = repo / "pwned"
    hook = repo / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=repo, check=True)  # noqa: ASYNC221
    await modified_files(repo)
    assert not marker.exists()


@needs_git
def test_common_dir_is_absolute_and_shared_with_worktrees(repo: Path, tmp_path: Path) -> None:
    assert common_dir(repo) == repo / ".git"
    subprocess.run(
        ["git", "-c", "user.email=t@e.x", "-c", "user.name=t", "commit", "-qam", "x"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", str(wt)], cwd=repo, check=True)
    assert common_dir(wt) == repo / ".git"


def test_common_dir_outside_a_repo(tmp_path: Path) -> None:
    assert common_dir(tmp_path) is None


def test_common_dir_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _n="": None)
    assert common_dir(tmp_path) is None
