"""End-to-end: honk's ACP client against a real (scripted) ACP agent subprocess."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import TextContentBlock

from honk.agent.apps import parse_mcp_app
from honk.agent.options import InvalidValueError
from honk.agent.session import (
    AgentSession,
    AgentStartError,
    OptionUnavailableError,
    ProviderSwitch,
    ProviderWaitError,
    agent_error_text,
    resolve_command,
)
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


async def test_goose_waiting_out_a_spent_quota_ends_the_turn(session: AgentSession) -> None:
    """#52: goose says nothing over ACP while it sleeps on a 429, only in its own log."""
    async with asyncio.timeout(20):
        with pytest.raises(ProviderWaitError) as err:
            await session.prompt(t("backoff 3600s"))
    assert err.value.wait.seconds == 3600
    assert err.value.wait.details == (
        "Daily credit limit exceeded: 5000000/5000000 credits used. Quota resets in 3h 20m. "
        'Need a "higher" limit?'
    )
    resp = await session.prompt(t("echo the session goes on"))
    assert resp.stop_reason == "end_turn"


@pytest.mark.parametrize(
    "prompt",
    [
        pytest.param("backoff 60s 1", id="a per-minute limit"),
        pytest.param("backoff 500ms 1", id="under a second"),
        pytest.param("backoff 3600s 1 another-session", id="another goose's session"),
    ],
)
async def test_waits_that_dont_end_the_turn(
    session: AgentSession,
    events: RecordingEvents,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    monkeypatch.setattr("honk.agent.goose_log.POLL_SECONDS", 0.05)
    resp = await session.prompt(t(prompt))
    assert resp.stop_reason == "end_turn"
    assert events.text() == "recovered"


async def test_a_wait_logged_before_the_turn_doesnt_end_it(
    session: AgentSession, events: RecordingEvents, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("honk.agent.goose_log.POLL_SECONDS", 0.05)
    with pytest.raises(ProviderWaitError):
        await session.prompt(t("backoff 3600s"))
    resp = await session.prompt(t("backoff 1s 1"))
    assert resp.stop_reason == "end_turn"
    assert events.text() == "recovered"


async def test_modes_and_config(session: AgentSession) -> None:
    await session.set_mode("auto")
    assert session.modes is not None
    assert session.modes.current_mode_id == "auto"
    with pytest.raises(ValueError, match="unknown mode"):
        await session.set_mode("nope")
    await session.set_config_option("model", "large")
    assert session.option_value("model") == "large"
    session.apply_mode("ask")
    assert session.modes.current_mode_id == "ask"
    session.apply_config_options([])
    assert session.config_options == []


async def test_choose_checks_before_sending(session: AgentSession) -> None:
    """#31: the session-level setter #33's --resume --model uses."""
    assert await session.choose("model", "LARGE") == "large"
    assert session.option_value("model") == "large"
    with pytest.raises(InvalidValueError, match="did you mean `large`"):
        await session.choose("model", "larg")
    with pytest.raises(OptionUnavailableError, match="doesn't offer a mode choice"):
        await session.choose("mode", "auto")  # a mode, not a config option, on this agent
    assert session.option_value("model") == "large"


async def test_switch_provider_in_place(session: AgentSession) -> None:
    """#32: same session, new provider; the model is checked against the new list."""
    sid = session.session_id
    assert await session.switch_provider("other", "o-max") == ProviderSwitch(
        "fake", "other", "small", "o-max"
    )
    assert session.session_id == sid
    # Already on that provider: only the model changes.
    assert await session.switch_provider("other", "o-mini") == ProviderSwitch(
        "other", "other", "o-max", "o-mini"
    )
    with pytest.raises(RequestError) as err:
        await session.switch_provider("broken")
    assert agent_error_text(err.value).endswith("Configuration value not found: BROKEN_API_KEY")
    assert session.option_value("provider") == "other"


async def test_switch_provider_after_load(session: AgentSession) -> None:
    """#33 resumes a session, then switches it with the same call."""
    await session.load_session("old-2")
    done = await session.switch_provider("other", "o-max")
    assert (done.provider, done.model, session.session_id) == ("other", "o-max", "old-2")


async def test_switch_provider_without_the_option(session: AgentSession) -> None:
    session.apply_config_options([o for o in session.config_options if o.id != "provider"])
    with pytest.raises(OptionUnavailableError, match="doesn't offer a provider choice"):
        await session.switch_provider("other")


def test_agent_error_text() -> None:
    assert agent_error_text(RequestError(-32603, "Internal error", "the reason")) == "the reason"
    assert agent_error_text(RequestError(-32602, "Invalid params", {"x": 1})) == (
        'Invalid params: {"x": 1}'
    )
    assert agent_error_text(RequestError(-32603, "Internal error")) == "Internal error"
    assert agent_error_text(ValueError("plain")) == "plain"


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
