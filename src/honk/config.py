"""User configuration, loaded from TOML.

Lookup order (first hit wins):

1. ``--config PATH`` on the command line
2. ``$HONK_CONFIG``
3. ``<user config dir>/honk/config.toml`` (via :mod:`platformdirs`)

Every field has a default, so running with no config file at all is supported.
"""

from __future__ import annotations

import os
import shlex
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from platformdirs import user_config_path, user_log_path
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

type ToolKind = Literal[
    "read", "edit", "delete", "move", "search", "execute", "think", "fetch", "switch_mode", "other"
]


def _split_command(value: object) -> object:
    """Accept either ``"goose acp"`` or ``["goose", "acp"]`` for commands."""
    if isinstance(value, str):
        return shlex.split(value, posix=os.name != "nt")
    return value


type Command = Annotated[list[str], BeforeValidator(_split_command), Field(min_length=1)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentConfig(_Section):
    command: Command = ["goose", "acp"]
    """Executable plus arguments that start an ACP agent speaking JSON-RPC over stdio."""
    env: dict[str, str] = {}
    """Extra environment variables for the agent process (merged over the inherited env)."""
    startup_timeout: float = 30.0


class PermissionsConfig(_Section):
    auto_approve: list[ToolKind] = ["read", "search", "think", "fetch"]
    """Tool-call kinds that are approved without prompting."""
    yolo: bool = False
    """Approve everything. Equivalent to ``--yolo``."""


class FsConfig(_Section):
    allow_outside_workspace: bool = False
    """Allow the agent to read/write files outside the session cwd via the client fs API."""


class ClientConfig(_Section):
    """Which client-side ACP capabilities honk offers the agent (#8, ADR-0001).

    honk enforces these in its own handlers regardless of what the agent does with
    the advertisement, so they hold even against an agent that ignores it.
    """

    fs: Literal["read-write", "read-only", "off"] = "read-write"
    """Client filesystem API: ``fs/read_text_file`` and ``fs/write_text_file``."""
    terminal: bool = True
    """Client terminal API: all ``terminal/*`` methods."""

    @property
    def fs_read(self) -> bool:
        return self.fs != "off"

    @property
    def fs_write(self) -> bool:
        return self.fs == "read-write"


class IdeConfig(_Section):
    mode: Literal["auto", "vscode", "off"] = "auto"
    attach_active_editor: bool = True
    """Attach the active VS Code editor file to each prompt as a resource link."""
    storage_dir: Path | None = None
    """Override the VS Code ``workspaceStorage`` directory (e.g. for Insiders/VSCodium)."""
    cli: str | None = None
    """Editor CLI used to open files (``code``, ``code-insiders``, ``cursor``...)."""
    open_edited_files: bool = False
    """Open files in the editor when the agent writes them."""


class UiConfig(_Section):
    inline: bool = False
    """Run inline (below the shell prompt, keeps scrollback) instead of full-screen."""
    show_thoughts: bool = True
    theme: str | None = None
    confirm_quit: bool = True
    """Ask before quitting with Ctrl+D (the dialog's "Don't ask again" also turns it off)."""


class Config(_Section):
    agent: AgentConfig = AgentConfig()
    permissions: PermissionsConfig = PermissionsConfig()
    fs: FsConfig = FsConfig()
    client: ClientConfig = ClientConfig()
    ide: IdeConfig = IdeConfig()
    ui: UiConfig = UiConfig()


def default_config_path() -> Path:
    if env := os.environ.get("HONK_CONFIG"):
        return Path(env).expanduser()
    return user_config_path("honk", appauthor=False) / "config.toml"


def log_dir() -> Path:
    return user_log_path("honk", appauthor=False)


def load_config(path: Path | None = None) -> Config:
    """Load configuration. A missing *default* file is fine; a missing explicit file is not."""
    explicit = path is not None
    path = path or default_config_path()
    if not path.exists():
        if explicit:
            raise FileNotFoundError(path)
        return Config()
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return Config.model_validate(data)


EXAMPLE_CONFIG = """\
# honk configuration — all keys are optional.

[agent]
# Any ACP agent works; goose is the default.
command = ["goose", "acp"]
# env = { GOOSE_PROVIDER = "openai", GOOSE_MODEL = "gpt-4o" }

[permissions]
# Tool kinds approved without asking:
# read, edit, delete, move, search, execute, think, fetch, switch_mode, other
auto_approve = ["read", "search", "think", "fetch"]
yolo = false

[fs]
allow_outside_workspace = false

[client]
# What honk lets the agent do on this machine through ACP. Enforced by honk
# itself, not just advertised. For an agent running in a container, VM or on
# another host, honk is its only way onto this machine, so consider:
#   fs = "read-only"   and   terminal = false
fs = "read-write"          # read-write | read-only | off
terminal = true

[ide]
mode = "auto"               # auto | vscode | off
attach_active_editor = true
# storage_dir = "~/.config/Code - Insiders/User/workspaceStorage"
# cli = "code"
open_edited_files = false

[ui]
inline = false
show_thoughts = true
confirm_quit = true        # ask before Ctrl+D quits honk
"""
