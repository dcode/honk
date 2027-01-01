from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from acp.schema import PermissionOption, ToolCallUpdate

from honk.agent.client import PermissionDecision
from honk.config import AgentConfig, Config, IdeConfig

FAKE_AGENT = Path(__file__).parent / "fake_agent.py"


@pytest.fixture(autouse=True)
def _isolate(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep config/log dirs, goose's included, out of the real home directory."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HONK_CONFIG", str(home / "config.toml"))
    monkeypatch.setenv("HONK_STATE_DIR", str(home / "state"))
    monkeypatch.setenv("GOOSE_PATH_ROOT", str(home / "goose"))
    monkeypatch.setattr("honk.config.log_dir", lambda: home / "logs")
    monkeypatch.setattr("honk.agent.session.log_dir", lambda: home / "logs")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "main.py").write_text("print('hi')\n")
    return ws.resolve()


@pytest.fixture
def config() -> Config:
    return Config(
        agent=AgentConfig(command=[sys.executable, str(FAKE_AGENT)], startup_timeout=15),
        ide=IdeConfig(mode="off"),
    )


@dataclass
class RecordingEvents:
    updates: list[Any] = field(default_factory=list[Any])
    written: list[Path] = field(default_factory=list[Path])
    terminals: list[str] = field(default_factory=list[str])
    permission_answer: str | None = "yes"
    permission_requests: list[ToolCallUpdate] = field(default_factory=list[ToolCallUpdate])
    offered: list[list[str]] = field(default_factory=list[list[str]])
    always_notes: list[str | None] = field(default_factory=list[str | None])
    warnings: list[str | None] = field(default_factory=list[str | None])

    async def on_session_update(self, session_id: str, update: Any) -> None:
        self.updates.append(update)

    async def ask_permission(
        self,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        *,
        always_note: str | None = None,
        warning: str | None = None,
    ) -> PermissionDecision:
        self.permission_requests.append(tool_call)
        self.offered.append([o.option_id for o in options])
        self.always_notes.append(always_note)
        self.warnings.append(warning)
        return PermissionDecision(option_id=self.permission_answer)

    def on_file_written(self, path: Path) -> None:
        self.written.append(path)

    def on_terminal_started(self, terminal_id: str, display: str) -> None:
        self.terminals.append(display)

    def text(self) -> str:
        return "".join(
            getattr(u.content, "text", "")
            for u in self.updates
            if u.session_update == "agent_message_chunk"
        )


@pytest.fixture
def events() -> RecordingEvents:
    return RecordingEvents()
