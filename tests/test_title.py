from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest

from honk import title


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def named(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the process title instead of renaming the test runner."""
    names: list[str] = []
    monkeypatch.setattr(title, "setproctitle", names.append)
    return names


def test_sets_and_restores_the_terminal_title(
    monkeypatch: pytest.MonkeyPatch, named: list[str]
) -> None:
    out = Tty()
    monkeypatch.setattr(sys, "__stderr__", out)

    def crash() -> None:
        with title.terminal_title():
            assert out.getvalue() == f"\x1b[22;2t\x1b]2;{title.TITLE}\x07"
            raise RuntimeError

    with pytest.raises(RuntimeError):
        crash()
    assert out.getvalue().endswith("\x1b[23;2t")  # restored after a crash too
    assert named == [title.TITLE]


@pytest.mark.parametrize("out", [None, io.StringIO()])
def test_no_escape_codes_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch, out: io.StringIO | None
) -> None:
    monkeypatch.setattr(sys, "__stderr__", out)
    with title.terminal_title():
        pass
    assert out is None or out.getvalue() == ""


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_vscode_sees_honk_as_the_process_name() -> None:
    code = (
        "from honk.title import terminal_title\n"
        "with terminal_title(): print(open('/proc/self/cmdline', encoding='utf-8').read())"
    )
    env = {"PYTHONPATH": str(Path(title.__file__).parents[1]), "PYTHONIOENCODING": "utf-8"}
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, check=True, env=env
    ).stdout.decode()
    # As VS Code does: up to the first NUL, then up to the first space.
    assert out.split("\0")[0].split(" ")[0] == "🪿\u00a0honk"
