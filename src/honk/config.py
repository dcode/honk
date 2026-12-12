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
from typing import Annotated, Any, Literal, cast

from platformdirs import user_config_path, user_log_path
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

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
    auto_approve: list[ToolKind] = ["read", "search", "think"]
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


# Published quota tiers, used only as defaults (#24). Limits change and accounts move
# between tiers, so every value can be overridden and the gateway's own
# X-RateLimit-Limit-* headers take precedence at runtime.
TIER_PRESETS: dict[str, dict[str, int]] = {
    "tier0": {"daily_credits": 2_000_000, "tpm": 200_000, "rpm": 60, "concurrency": 20},
    "tier1": {"daily_credits": 5_000_000, "tpm": 500_000, "rpm": 120, "concurrency": 50},
}
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
METERED_PATHS = (
    "/v1/chat/completions",
    "/v1/embeddings",
    "/v1/messages",
    "/v1/responses",
)


def _weights(value: Any) -> Any:
    """Accept ``[in, out]`` from TOML for a model's credit weights."""
    if isinstance(value, list):
        return tuple(cast("list[object]", value))
    return value


type Weights = Annotated[tuple[int, int], BeforeValidator(_weights)]


class ProxyLimitsConfig(_Section):
    tier: Literal["tier0", "tier1", "custom"] = "tier1"
    """Preset to start from; ``custom`` requires every value below."""
    daily_credits: int | None = Field(default=None, ge=0)
    tpm: int | None = Field(default=None, ge=0)
    rpm: int | None = Field(default=None, ge=0)
    concurrency: int | None = Field(default=None, ge=1)

    def resolved(self) -> dict[str, int]:
        """Effective configured limits: preset values with overrides applied."""
        base = dict(TIER_PRESETS.get(self.tier, {}))
        for key in ("daily_credits", "tpm", "rpm", "concurrency"):
            if (value := getattr(self, key)) is not None:
                base[key] = value
        missing = {"daily_credits", "tpm", "rpm", "concurrency"} - base.keys()
        if missing:
            raise ValueError(f"[proxy.limits] tier = 'custom' needs: {', '.join(sorted(missing))}")
        return base


class ProxyConfig(_Section):
    """Local rate-limit proxy in front of the LLM gateway (#24)."""

    enabled: bool = False
    """Have honk point the agent at the proxy (and show usage in the status bar)."""
    listen: str = "127.0.0.1:8787"
    upstream: str | None = None
    """Real gateway base URL, e.g. ``https://gateway.example``."""
    agent_host_env: str = "OPENAI_HOST"
    """Environment variable honk sets so the agent's provider talks to the proxy."""
    api_key_env: str | None = None
    """Name of an env var holding the API key, added when a client sends none."""
    ca_file: Path | None = None
    """Extra CA bundle for the upstream TLS connection (corporate CAs)."""
    safety_margin: float = Field(default=0.05, ge=0, lt=1)
    """Stay this fraction below each limit."""
    max_wait: float = Field(default=60.0, ge=0)
    """Longest a request is held for per-minute limits / concurrency before a 429."""
    burst_retries: int = Field(default=3, ge=0)
    """Times to retry an upstream burst 429 (concurrency/TPM/RPM) before passing it on."""
    default_output_tokens: int = Field(default=1024, ge=0)
    """Output tokens reserved when a request doesn't say (reconciled afterwards)."""
    inject_stream_usage: bool = True
    """Ask for ``stream_options.include_usage`` on streamed chat completions."""
    metered_paths: list[str] = list(METERED_PATHS)
    limits: ProxyLimitsConfig = ProxyLimitsConfig()
    multipliers: dict[str, Weights] = {}
    """Per-model ``[input, output]`` credit weights overriding the gateway's
    ``/v1/models``; the key ``default`` applies to models the gateway doesn't list."""

    @field_validator("listen")
    @classmethod
    def _loopback_only(cls, value: str) -> str:
        host, sep, port = value.rpartition(":")
        host = host.strip("[]")
        if not sep or not port.isdigit() or host not in LOOPBACK_HOSTS:
            raise ValueError("listen must be a loopback address with a port, e.g. 127.0.0.1:8787")
        return value

    @property
    def listen_host(self) -> str:
        return self.listen.rpartition(":")[0].strip("[]")

    @property
    def listen_port(self) -> int:
        return int(self.listen.rpartition(":")[2])

    @property
    def base_url(self) -> str:
        host = self.listen_host
        return (
            f"http://[{host}]:{self.listen_port}"
            if ":" in host
            else f"http://{host}:{self.listen_port}"
        )


class Config(_Section):
    agent: AgentConfig = AgentConfig()
    permissions: PermissionsConfig = PermissionsConfig()
    fs: FsConfig = FsConfig()
    client: ClientConfig = ClientConfig()
    ide: IdeConfig = IdeConfig()
    ui: UiConfig = UiConfig()
    proxy: ProxyConfig = ProxyConfig()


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
# "fetch" is deliberately not auto-approved: combined with auto-approved reads, an injected
# prompt could exfiltrate workspace data or query cloud metadata endpoints (169.254.169.254).
auto_approve = ["read", "search", "think"]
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

[proxy]
# Local rate-limit proxy in front of your LLM gateway (#24). Run it with
# `honk proxy serve`, or `honk proxy install-launchd` on macOS to share it with goose
# outside honk (point that goose's OPENAI_HOST at the listen address).
enabled = false              # honk points goose at it and shows usage in the status bar
listen = "127.0.0.1:8787"
# upstream = "https://gateway.example"
agent_host_env = "OPENAI_HOST"
# api_key_env = "GATEWAY_API_KEY"   # used only when a client sends no key
safety_margin = 0.05
max_wait = 60

[proxy.limits]
tier = "tier1"               # tier0 | tier1 | custom (custom needs all four below)
# daily_credits = 25_000_000
# tpm = 1_000_000
# rpm = 300
# concurrency = 100

[proxy.multipliers]          # optional; normally read from the gateway's /v1/models
# default = [5, 5]
# "some-model" = [1, 2]
"""
