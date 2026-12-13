from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

import pytest

from honk.agent.terminals import (
    OUTPUT_LIMIT_MAX,
    ManagedTerminal,
    ShellSyntaxError,
    TerminalError,
    TerminalManager,
    clamp_output_limit,
    command_argv,
)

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


async def test_never_runs_a_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#12: a whole shell line is not handed to a shell; it is one (missing) program."""

    def no_shell(*_: object, **__: object) -> None:
        pytest.fail("create_subprocess_shell must not be used")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", no_shell)
    mgr = TerminalManager()
    marker = tmp_path / "pwned"
    with pytest.raises(OSError):  # noqa: PT011 - FileNotFoundError/PermissionError by OS
        await mgr.create(f"echo a; touch {marker}", cwd=tmp_path)
    assert not marker.exists()


# ------------------------------------------------------------ command_argv (#12)
@pytest.mark.parametrize(
    ("command", "args", "argv"),
    [
        ("git", ["status", "--short"], ["git", "status", "--short"]),  # ACP form: untouched
        ("git", None, ["git"]),
        ("echo a; rm -rf x", ["y"], ["echo a; rm -rf x", "y"]),  # args given: never split
        ("ls -la", None, ["ls", "-la"]),
        ("grep -E 'a|b' file.txt", None, ["grep", "-E", "a|b", "file.txt"]),  # quoted
        ('git commit -m "fix: it works"', None, ["git", "commit", "-m", "fix: it works"]),
        ("echo it\\;s", None, ["echo", "it;s"]),  # escaped
        ("git log HEAD~1 a#b", None, ["git", "log", "HEAD~1", "a#b"]),  # not word-initial
        ("echo '$HOME'", None, ["echo", "$HOME"]),  # single quotes: literal
    ],
)
def test_command_argv_posix(command: str, args: list[str] | None, argv: list[str]) -> None:
    assert command_argv(command, args, windows=False) == argv


@pytest.mark.parametrize(
    "command",
    [
        "echo a | tr a b",
        "make && make install",
        "ls; rm -rf ~",
        "echo hi > out.txt",
        "cat < in",
        "sleep 1 &",
        "echo $HOME",
        'echo "$(id)"',  # expansion inside double quotes
        "echo `id`",
        "rm *.tmp",
        "ls ~/x",
        "echo a # comment",
        "(cd x)",
        "echo a\nrm -rf b",
        "FOO=bar make",  # assignment prefix
        "echo 'unterminated",
    ],
)
def test_command_argv_refuses_shell_syntax(command: str) -> None:
    with pytest.raises(ShellSyntaxError):
        command_argv(command, None, windows=False)


def test_command_argv_existing_program_with_spaces(tmp_path: Path) -> None:
    prog = tmp_path / "my tool"
    prog.write_text("")
    prog.chmod(0o755)
    if sys.platform != "win32":
        assert command_argv(str(prog), None, windows=False) == [str(prog)]


@pytest.mark.parametrize(
    ("command", "argv"),
    [
        (r"C:\Tools\x.exe --flag C:\dir", [r"C:\Tools\x.exe", "--flag", r"C:\dir"]),
        ("dir /b", ["dir", "/b"]),
    ],
)
def test_command_argv_windows_splits_on_whitespace(command: str, argv: list[str]) -> None:
    assert command_argv(command, None, windows=True) == argv


@pytest.mark.parametrize(
    "command",
    [
        "dir | more",
        "a & b",
        "echo %PATH%",
        'x.exe "a b"',
        "echo ^&",
        "x\r\ny",
        # PowerShell: separator, variable, escape
        "del foo; dir",
        "echo $env:PATH",
        "echo `n",
    ],
)
def test_command_argv_windows_refuses_cmd_syntax(command: str) -> None:
    with pytest.raises(ShellSyntaxError):
        command_argv(command, None, windows=True)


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


@pytest.mark.parametrize(
    ("requested", "limit"),
    [
        (None, OUTPUT_LIMIT_MAX),
        (0, OUTPUT_LIMIT_MAX),
        (-1, OUTPUT_LIMIT_MAX),
        (1, 1),
        (OUTPUT_LIMIT_MAX, OUTPUT_LIMIT_MAX),
        (OUTPUT_LIMIT_MAX + 1, OUTPUT_LIMIT_MAX),
        (2**62, OUTPUT_LIMIT_MAX),
    ],
)
def test_clamp_output_limit(requested: int | None, limit: int) -> None:
    assert OUTPUT_LIMIT_MAX == 1_000_000
    assert clamp_output_limit(requested) == limit


async def test_create_clamps_agent_output_limit(tmp_path: Path) -> None:
    mgr = TerminalManager()
    big = await mgr.create(sys.executable, ["-c", "pass"], cwd=tmp_path, output_byte_limit=2**40)
    default = await mgr.create(sys.executable, ["-c", "pass"], cwd=tmp_path)
    assert big.byte_limit == default.byte_limit == OUTPUT_LIMIT_MAX
    await mgr.close()
