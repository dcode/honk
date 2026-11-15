from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

import pytest

from honk.agent.terminals import ManagedTerminal, TerminalError, TerminalManager

if TYPE_CHECKING:
    from pathlib import Path


async def test_run_and_capture(tmp_path: Path) -> None:
    mgr = TerminalManager()
    t = await mgr.create(
        sys.executable, ["-c", "print('hi'); import sys; sys.exit(3)"], cwd=tmp_path
    )
    assert t.id in mgr
    await mgr.wait(t.id)
    assert t.exit_code == 3
    assert t.text().strip() == "hi"
    assert t.display.startswith(sys.executable)
    await mgr.release(t.id)
    assert t.id not in mgr


async def test_env_and_cwd(tmp_path: Path) -> None:
    mgr = TerminalManager()
    code = "import os; print(os.environ['HONK_T'], os.getcwd())"
    t = await mgr.create(sys.executable, ["-c", code], cwd=tmp_path, env={"HONK_T": "v"})
    await mgr.wait(t.id)
    assert t.text().split() == ["v", str(tmp_path)]


@pytest.mark.skipif(sys.platform == "win32", reason="posix shell syntax")
async def test_shell_fallback(tmp_path: Path) -> None:
    mgr = TerminalManager()
    t = await mgr.create("echo a | tr a b", cwd=tmp_path)
    await mgr.wait(t.id)
    assert t.text().strip() == "b"


async def test_kill(tmp_path: Path) -> None:
    mgr = TerminalManager()
    t = await mgr.create(sys.executable, ["-c", "import time; time.sleep(30)"], cwd=tmp_path)
    await asyncio.wait_for(mgr.kill(t.id), 5)
    assert t.exit_code is not None
    await mgr.kill(t.id)  # idempotent
    await mgr.close()


async def test_unknown(tmp_path: Path) -> None:
    mgr = TerminalManager()
    with pytest.raises(TerminalError):
        mgr.get("nope")


def test_truncation_utf8_boundary() -> None:
    t = ManagedTerminal(id="x", command="c", args=[], process=None, byte_limit=5)  # type: ignore[arg-type]
    t.append(b"ab")
    assert not t.truncated
    t.append("é€xyz".encode())  # 2 + 3 + 3 bytes
    assert t.truncated
    assert len(t.buffer) <= 5
    assert t.text() == "xyz" or t.text().endswith("xyz")
    assert "�" not in t.text()
