"""Clipboard helpers: which ones apply where, and running them."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

from honk import clipboard
from honk.clipboard import Helper, copy_with_helpers, helper_routes
from honk.environment import Host, TerminalEnv

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def names(
    os_name: str,
    env: dict[str, str] | None = None,
    *,
    missing: tuple[str, ...] = (),
    is_ssh: bool = False,
    is_wsl: bool = False,
    in_tmux: bool = False,
) -> list[list[str]]:
    term = TerminalEnv(Host.UNKNOWN, os_name, is_ssh=is_ssh, is_wsl=is_wsl, in_tmux=in_tmux)
    routes = helper_routes(term, env or {}, lambda name: None if name in missing else name)
    return [[h.argv[0] for h in route] for route in routes]


def test_local_helpers_per_platform() -> None:
    assert names("Darwin") == [["pbcopy"]]
    assert names("Windows") == [["clip.exe"]]
    assert names("Linux", is_wsl=True) == [["clip.exe"]]
    assert names("Linux") == []  # headless
    assert names("Linux", {"WAYLAND_DISPLAY": "wayland-0"}) == [["wl-copy"]]
    both = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    assert names("Linux", both, missing=("wl-copy",)) == [["xclip", "xsel"]]


def test_ssh_skips_the_remote_clipboard_but_keeps_tmux() -> None:
    assert names("Darwin", is_ssh=True) == []
    assert names("Linux", {"DISPLAY": ":10"}, is_ssh=True, in_tmux=True) == [["tmux", "tmux"]]
    assert names("Darwin", in_tmux=True) == [["tmux", "tmux"], ["pbcopy"]]


def writer(path: Path, code: int = 0, encoding: str = "utf-8") -> Helper:
    script = (
        "import sys, pathlib; "
        "pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read()); "
        "sys.exit(int(sys.argv[2]))"
    )
    return Helper((sys.executable, "-c", script, str(path), str(code)), encoding)


async def test_falls_back_within_a_route_and_runs_every_route(tmp_path: Path) -> None:
    a, b, c, d = (tmp_path / n for n in "abcd")
    missing = Helper((str(tmp_path / "no-such-helper"),))
    await copy_with_helpers(
        "héllo\n", [[missing, writer(a, 1), writer(b), writer(c)], [writer(d, 0, "utf-16-le")]]
    )
    assert a.exists()
    assert b.read_bytes() == "héllo\n".encode()
    assert not c.exists()  # b worked
    assert d.read_bytes() == "héllo\n".encode("utf-16-le")


async def test_hung_helper_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clipboard, "HELPER_TIMEOUT", 0.2)
    hang = Helper((sys.executable, "-c", "import time; time.sleep(60)"))
    async with asyncio.timeout(10):
        await copy_with_helpers("x", [[hang]])


async def test_pbcopy_gets_a_utf8_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    async def fake_exec(*argv: str, env: dict[str, str], **_: object) -> None:
        seen.update(env)
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(clipboard.asyncio, "create_subprocess_exec", fake_exec)
    await copy_with_helpers("é", [[Helper(("pbcopy",))]])
    assert seen["LC_CTYPE"] == "UTF-8"
