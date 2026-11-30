"""[client] capability toggles (#8): advertised at initialize, enforced in the handlers."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Literal

import pytest
from acp import RequestError
from acp.schema import TextContentBlock

from honk.agent.client import HonkClient
from honk.agent.session import AgentSession, client_capabilities
from honk.config import ClientConfig, Config, load_config

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import RecordingEvents

type FsMode = Literal["read-write", "read-only", "off"]
METHOD_NOT_FOUND = -32601


def test_defaults_and_config_file(tmp_path: Path) -> None:
    assert ClientConfig() == ClientConfig(fs="read-write", terminal=True)
    p = tmp_path / "c.toml"
    p.write_text('[client]\nfs = "read-only"\nterminal = false\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.client == ClientConfig(fs="read-only", terminal=False)
    assert cfg.fs.allow_outside_workspace is False  # [fs] untouched


def test_invalid_fs_mode_rejected() -> None:
    with pytest.raises(ValueError, match="fs"):
        Config.model_validate({"client": {"fs": "write-only"}})


@pytest.mark.parametrize(
    ("fs", "terminal", "read", "write"),
    [
        ("read-write", True, True, True),
        ("read-only", True, True, False),
        ("off", False, False, False),
    ],
)
def test_advertised_capabilities(fs: FsMode, terminal: bool, read: bool, write: bool) -> None:
    caps = client_capabilities(ClientConfig(fs=fs, terminal=terminal))
    assert caps.fs is not None
    assert (caps.fs.read_text_file, caps.fs.write_text_file, caps.terminal) == (
        read,
        write,
        terminal,
    )


def _client(workspace: Path, events: RecordingEvents, fs: FsMode, *, terminal: bool) -> HonkClient:
    cfg = Config(client=ClientConfig(fs=fs, terminal=terminal))
    client = HonkClient(cfg, workspace, events)
    client.begin_turn()  # capability checks are separate from the Active-Turn gate (#11)
    events.permission_answer = "allow_once"
    return client


async def _rejected(coro: object, method: str) -> None:
    with pytest.raises(RequestError) as info:
        await coro  # type: ignore[misc]
    assert info.value.code == METHOD_NOT_FOUND
    assert method in str(info.value.data or info.value)


async def test_read_only_blocks_writes(workspace: Path, events: RecordingEvents) -> None:
    client = _client(workspace, events, "read-only", terminal=True)
    target = workspace / "main.py"
    assert "print" in (await client.read_text_file("s", str(target))).content
    await _rejected(client.write_text_file("s", str(target), "x"), "fs/write_text_file")
    assert "print" in target.read_text()  # untouched
    assert events.written == []


async def test_fs_off_blocks_reads_and_writes(workspace: Path, events: RecordingEvents) -> None:
    client = _client(workspace, events, "off", terminal=True)
    target = str(workspace / "main.py")
    await _rejected(client.read_text_file("s", target), "fs/read_text_file")
    await _rejected(client.write_text_file("s", target, "x"), "fs/write_text_file")


async def test_terminal_off_blocks_every_terminal_method(
    workspace: Path, events: RecordingEvents
) -> None:
    # Create a real terminal while enabled, then disable: even cleanup/inspection
    # methods must be refused, as the agent was told terminals don't exist.
    enabled = _client(workspace, events, "read-write", terminal=True)
    tid = (await enabled.create_terminal("s", sys.executable, ["-c", "pass"])).terminal_id
    disabled = _client(workspace, events, "read-write", terminal=False)
    disabled.terminals = enabled.terminals
    await _rejected(disabled.create_terminal("s", sys.executable, ["-V"]), "terminal/create")
    await _rejected(disabled.terminal_output("s", tid), "terminal/output")
    await _rejected(disabled.wait_for_terminal_exit("s", tid), "terminal/wait_for_exit")
    await _rejected(disabled.kill_terminal("s", tid), "terminal/kill")
    await _rejected(disabled.release_terminal("s", tid), "terminal/release")
    assert events.terminals == [f"{sys.executable} -c pass"]  # only the enabled one ran
    await enabled.terminals.close()


@pytest.mark.parametrize(
    ("fs", "terminal", "expected"),
    [
        ("read-write", True, "read=True write=True terminal=True"),
        ("read-only", False, "read=True write=False terminal=False"),
        ("off", False, "read=False write=False terminal=False"),
    ],
)
async def test_handshake_advertises_config(
    config: Config,
    workspace: Path,
    events: RecordingEvents,
    fs: FsMode,
    terminal: bool,
    expected: str,
) -> None:
    cfg = config.model_copy(update={"client": ClientConfig(fs=fs, terminal=terminal)})
    session = AgentSession(cfg, workspace, events)
    await session.start()
    try:
        await session.prompt([TextContentBlock(type="text", text="caps")])
        assert events.text().strip() == expected
    finally:
        await session.close()


async def test_agent_ignoring_advertisement_is_still_refused(
    config: Config, workspace: Path, events: RecordingEvents
) -> None:
    """End to end: the fake agent writes anyway; honk refuses and nothing is written."""
    cfg = config.model_copy(update={"client": ClientConfig(fs="read-only")})
    session = AgentSession(cfg, workspace, events)
    await session.start()
    target = workspace / "out.txt"
    try:
        with pytest.raises(RequestError):
            await session.prompt([TextContentBlock(type="text", text=f"write {target}")])
        assert not target.exists()
    finally:
        await session.close()


def test_example_config_documents_client_section() -> None:
    from honk.config import EXAMPLE_CONFIG

    assert "[client]" in EXAMPLE_CONFIG
    assert 'fs = "read-only"' in EXAMPLE_CONFIG
    assert "terminal = false" in EXAMPLE_CONFIG
