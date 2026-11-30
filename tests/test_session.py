"""End-to-end: honk's ACP client against a real (scripted) ACP agent subprocess."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import TextContentBlock

from honk.agent.apps import parse_mcp_app
from honk.agent.session import AgentSession, AgentStartError, resolve_command
from honk.config import AgentConfig, Config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from honk.agent.prompt import PromptBlock
    from tests.conftest import RecordingEvents


def t(s: str) -> list[PromptBlock]:
    return [TextContentBlock(type="text", text=s)]


@pytest.fixture
async def session(
    config: Config, workspace: Path, events: RecordingEvents
) -> AsyncIterator[AgentSession]:
    s = AgentSession(config, workspace, events)
    await s.start()
    await s.new_session()
    yield s
    await s.close()


async def test_handshake(session: AgentSession) -> None:
    assert session.agent_name == "Fake Agent 9.9"
    assert session.prompt_capabilities.embedded_context
    assert session.can_load_session
    assert session.session_id == "sess-1"
    assert session.modes is not None
    assert session.modes.current_mode_id == "ask"


async def test_echo(session: AgentSession, events: RecordingEvents) -> None:
    resp = await session.prompt(t("echo hello world"))
    assert resp.stop_reason == "end_turn"
    assert events.text().strip() == "hello world"


async def test_fs_roundtrip(
    session: AgentSession, events: RecordingEvents, workspace: Path
) -> None:
    target = workspace / "out.txt"
    events.permission_answer = "allow_once"  # honk's own confirmation for the write (#11)
    await session.prompt(t(f"write {target}"))
    assert target.read_text() == "hello"
    events.updates.clear()
    await session.prompt(t(f"read {target}"))
    assert events.text() == "hello"


async def test_terminal(session: AgentSession, events: RecordingEvents) -> None:
    events.permission_answer = "allow_once"  # honk's own confirmation (#11)
    await session.prompt(t("term python3 -c print(7)"))
    assert "exit=0 out=7" in events.text()


async def test_permission(session: AgentSession, events: RecordingEvents) -> None:
    events.permission_answer = "no"
    await session.prompt(t("permission"))
    assert "outcome=no" in events.text()


async def test_cancel(session: AgentSession) -> None:
    task = asyncio.create_task(session.prompt(t("slow")))
    await asyncio.sleep(0.3)
    await session.cancel()
    resp = await asyncio.wait_for(task, 5)
    assert resp.stop_reason == "cancelled"


async def test_error(session: AgentSession) -> None:
    with pytest.raises(RequestError):
        await session.prompt(t("fail"))


async def test_modes_and_config(session: AgentSession) -> None:
    await session.set_mode("auto")
    assert session.modes is not None
    assert session.modes.current_mode_id == "auto"
    with pytest.raises(ValueError, match="unknown mode"):
        await session.set_mode("nope")
    await session.set_config_option("model", "large")
    assert session.config_options[0].current_value == "large"
    session.apply_mode("ask")
    assert session.modes.current_mode_id == "ask"
    session.apply_config_options([])
    assert session.config_options == []


async def test_load_session(session: AgentSession, events: RecordingEvents) -> None:
    events.updates.clear()
    await session.load_session("old-1")
    assert session.session_id == "old-1"
    kinds = [u.session_update for u in events.updates if "message" in u.session_update]
    assert kinds == ["user_message_chunk", "agent_message_chunk"]


async def test_prompt_creates_session_lazily(
    config: Config, workspace: Path, events: RecordingEvents
) -> None:
    s = AgentSession(config, workspace, events)
    await s.start()
    try:
        await s.prompt(t("echo lazy"))
        assert s.session_id is not None
    finally:
        await s.close()


def test_resolve_command_missing() -> None:
    with pytest.raises(AgentStartError, match="not found"):
        resolve_command(["definitely-not-goose-xyz"])


async def test_agent_that_exits(workspace: Path, events: RecordingEvents) -> None:
    import sys

    cfg = Config(
        agent=AgentConfig(
            command=[sys.executable, "-c", "import sys; sys.stderr.write('boom\\n')"],
            startup_timeout=5,
        )
    )
    s = AgentSession(cfg, workspace, events)
    with pytest.raises(AgentStartError, match="initialize"):
        await s.start()


async def test_unstarted_session_guards(
    config: Config, workspace: Path, events: RecordingEvents
) -> None:
    s = AgentSession(config, workspace, events)
    assert s.agent_name == Path(config.agent.command[0]).stem
    assert not s.can_load_session
    with pytest.raises(RuntimeError):
        _ = s.conn
    with pytest.raises(RuntimeError):
        await s.set_mode("x")
    with pytest.raises(RuntimeError):
        await s.set_config_option("x", "y")
    with pytest.raises(RuntimeError):
        await s.load_session("x")
    await s.cancel()  # no-op


async def test_mcp_app_metadata_survives_the_wire(
    session: AgentSession, events: RecordingEvents
) -> None:
    """goose's ``_meta.goose.mcpApp`` reaches the client intact through a real subprocess."""
    await session.prompt(t("app"))
    updates = [u for u in events.updates if u.session_update == "tool_call_update"]
    apps = [parse_mcp_app(u.field_meta, tool_call_id=u.tool_call_id) for u in updates]
    assert [a.resource_uri if a else None for a in apps] == ["ui://weather/forecast", None]
