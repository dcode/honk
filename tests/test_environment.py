from __future__ import annotations

import pytest

from honk.environment import Host, detect


def test_plain_terminal() -> None:
    env = detect({"TERM": "xterm-256color"})
    assert env.host is Host.UNKNOWN
    assert not env.is_editor_terminal
    assert env.editor_cli is None
    assert not env.is_ssh


def test_vscode_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name="": f"/bin/{name}" if name == "code" else None)
    env = detect({"TERM_PROGRAM": "vscode", "TERM_PROGRAM_VERSION": "1.99.0"})
    assert env.host is Host.VSCODE
    assert env.host_version == "1.99.0"
    assert env.editor_cli == "/bin/code"
    assert env.badges() == ["vscode"]
    assert not env.is_vscode_remote


def test_vscode_remote_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name="": None)
    env = detect(
        {
            "TERM_PROGRAM": "vscode",
            "VSCODE_IPC_HOOK_CLI": "/tmp/vscode-ipc.sock",
            "SSH_CONNECTION": "1 2 3 4",
        }
    )
    assert env.is_vscode_remote
    assert "ssh" in env.badges()
    assert any("Remote-SSH" in n for n in env.notes)
    assert any("CLI not found" in n for n in env.notes)


@pytest.mark.parametrize(
    ("env", "host"),
    [
        ({"TERM_PROGRAM": "vscode", "CURSOR_TRACE_ID": "x"}, Host.CURSOR),
        ({"TERM_PROGRAM": "vscode", "VSCODE_GIT_ASKPASS_NODE": "/opt/Windsurf/w"}, Host.WINDSURF),
        ({"TERMINAL_EMULATOR": "JetBrains-JediTerm"}, Host.JETBRAINS),
        ({"WT_SESSION": "abc"}, Host.WINDOWS_TERMINAL),
        ({"TERM_PROGRAM": "iTerm.app"}, Host.ITERM),
        ({"TERM_PROGRAM": "Apple_Terminal"}, Host.APPLE_TERMINAL),
        ({"TERM_PROGRAM": "WezTerm"}, Host.WEZTERM),
        ({"TERM_PROGRAM": "ghostty"}, Host.GHOSTTY),
        ({"TERM_PROGRAM": "tmux"}, Host.TMUX),
        ({"KITTY_WINDOW_ID": "1"}, Host.KITTY),
    ],
)
def test_hosts(env: dict[str, str], host: Host) -> None:
    assert detect(env).host is host


def test_flags() -> None:
    env = detect(
        {"SSH_TTY": "/dev/pts/1", "TMUX": "x", "WSL_DISTRO_NAME": "Ubuntu", "CODESPACES": "1"}
    )
    assert env.is_ssh
    assert env.is_wsl
    assert env.is_container
    assert env.badges() == ["ssh", "wsl", "container", "tmux"]


def test_cursor_prefers_cursor_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name="": f"/bin/{name}")
    assert detect({"TERM_PROGRAM": "vscode", "CURSOR_TRACE_ID": "1"}).editor_cli == "/bin/cursor"
    assert (
        detect({"TERM_PROGRAM": "vscode", "VSCODE_GIT_ASKPASS_NODE": "windsurf"}).editor_cli
        == "/bin/windsurf"
    )


def test_cli_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name="": None)
    assert detect({}, editor_cli_override="my-editor").editor_cli == "my-editor"
