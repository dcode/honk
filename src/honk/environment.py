"""Detect what kind of terminal we are running in.

Everything here is derived from environment variables only, so it is cheap,
side-effect free, and works the same locally, under WSL, or over SSH.
"""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


class Host(StrEnum):
    VSCODE = "vscode"
    CURSOR = "cursor"
    WINDSURF = "windsurf"
    JETBRAINS = "jetbrains"
    WINDOWS_TERMINAL = "windows-terminal"
    ITERM = "iterm"
    APPLE_TERMINAL = "apple-terminal"
    WEZTERM = "wezterm"
    GHOSTTY = "ghostty"
    KITTY = "kitty"
    TMUX = "tmux"
    UNKNOWN = "unknown"


_EDITOR_HOSTS = {Host.VSCODE, Host.CURSOR, Host.WINDSURF}


@dataclass(frozen=True, slots=True)
class TerminalEnv:
    host: Host
    os_name: str
    is_ssh: bool = False
    is_wsl: bool = False
    is_container: bool = False
    in_tmux: bool = False
    host_version: str | None = None
    editor_cli: str | None = None
    """Resolved path of an editor CLI that can open files in the hosting editor window."""
    notes: list[str] = field(default_factory=list[str])

    @property
    def is_editor_terminal(self) -> bool:
        return self.host in _EDITOR_HOSTS

    @property
    def is_vscode_remote(self) -> bool:
        """Integrated terminal of a VS Code Remote (SSH/WSL/container) window."""
        return self.is_editor_terminal and (self.is_ssh or self.is_wsl or self.is_container)

    def badges(self) -> list[str]:
        out: list[str] = []
        if self.host is not Host.UNKNOWN:
            out.append(self.host.value)
        if self.is_ssh:
            out.append("ssh")
        if self.is_wsl:
            out.append("wsl")
        if self.is_container:
            out.append("container")
        if self.in_tmux and self.host is not Host.TMUX:
            out.append("tmux")
        return out


def _detect_host(env: Mapping[str, str]) -> tuple[Host, str | None]:
    term_program = env.get("TERM_PROGRAM", "").lower()
    version = env.get("TERM_PROGRAM_VERSION")
    # VS Code forks all set TERM_PROGRAM=vscode; tell them apart by their own vars.
    if term_program == "vscode" or "VSCODE_IPC_HOOK_CLI" in env or "VSCODE_INJECTION" in env:
        if "CURSOR_TRACE_ID" in env or "cursor" in env.get("VSCODE_GIT_ASKPASS_NODE", "").lower():
            return Host.CURSOR, version
        if "windsurf" in env.get("VSCODE_GIT_ASKPASS_NODE", "").lower():
            return Host.WINDSURF, version
        return Host.VSCODE, version
    if env.get("TERMINAL_EMULATOR", "").startswith("JetBrains"):
        return Host.JETBRAINS, None
    if "WT_SESSION" in env:
        return Host.WINDOWS_TERMINAL, None
    mapping = {
        "iterm.app": Host.ITERM,
        "apple_terminal": Host.APPLE_TERMINAL,
        "wezterm": Host.WEZTERM,
        "ghostty": Host.GHOSTTY,
        "tmux": Host.TMUX,
    }
    if term_program in mapping:
        return mapping[term_program], version
    if "KITTY_WINDOW_ID" in env:
        return Host.KITTY, None
    return Host.UNKNOWN, None


def _is_wsl(env: Mapping[str, str]) -> bool:
    if "WSL_DISTRO_NAME" in env or "WSL_INTEROP" in env:
        return True
    return "microsoft" in platform.release().lower()


def _editor_cli_candidates(host: Host) -> list[str]:
    match host:
        case Host.CURSOR:
            return ["cursor", "code"]
        case Host.WINDSURF:
            return ["windsurf", "code"]
        case _:
            return ["code", "code-insiders", "codium"]


def detect(
    env: Mapping[str, str] | None = None, *, editor_cli_override: str | None = None
) -> TerminalEnv:
    env = os.environ if env is None else env
    host, version = _detect_host(env)
    notes: list[str] = []

    editor_cli: str | None = None
    if editor_cli_override:
        editor_cli = shutil.which(editor_cli_override) or editor_cli_override
    elif host in _EDITOR_HOSTS:
        # Inside an integrated terminal (including Remote-SSH) VS Code puts a CLI on
        # PATH that talks to *this* window through VSCODE_IPC_HOOK_CLI.
        for candidate in _editor_cli_candidates(host):
            if resolved := shutil.which(candidate):
                editor_cli = resolved
                break
        else:
            notes.append("editor CLI not found on PATH; /open is unavailable")

    is_ssh = any(k in env for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))
    is_container = "REMOTE_CONTAINERS" in env or "CODESPACES" in env
    if host in _EDITOR_HOSTS and is_ssh:
        notes.append(
            "VS Code Remote-SSH: editor state lives on the client machine; "
            "open-editor detection falls back to git."
        )

    return TerminalEnv(
        host=host,
        os_name=platform.system() or os.name,
        is_ssh=is_ssh,
        is_wsl=_is_wsl(env),
        is_container=is_container,
        in_tmux="TMUX" in env,
        host_version=version,
        editor_cli=editor_cli,
        notes=notes,
    )
