"""Active-Turn gate, Prior Approval de-duplication and local confirmation (#11)."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import (
    EnvVariable,
    PermissionOption,
    TextContentBlock,
    ToolCallLocation,
    ToolCallStart,
    ToolCallUpdate,
)

from honk.agent.client import HonkClient, PermissionDecision
from honk.agent.session import AgentSession
from honk.config import Config, PermissionsConfig

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import RecordingEvents

INVALID_PARAMS = -32602
AGENT_OPTS = [
    PermissionOption(option_id="yes", name="Allow", kind="allow_once"),
    PermissionOption(option_id="no", name="Deny", kind="reject_once"),
]


async def _invalid(coro: object) -> RequestError:
    with pytest.raises(RequestError) as info:
        await coro  # type: ignore[misc]
    assert info.value.code == INVALID_PARAMS
    return info.value


def client_for(workspace: Path, events: RecordingEvents, **perm: object) -> HonkClient:
    return HonkClient(Config(permissions=PermissionsConfig(**perm)), workspace, events)  # type: ignore[arg-type]


async def approve(client: HonkClient, events: RecordingEvents, call: ToolCallUpdate) -> None:
    events.permission_answer = "yes"
    resp = await client.request_permission("s", call, AGENT_OPTS)
    assert getattr(resp.outcome, "option_id", None) == "yes"


# ----------------------------------------------------------------- Active-Turn gate
async def test_acting_rpcs_refused_outside_a_turn(workspace: Path, events: RecordingEvents) -> None:
    client = client_for(workspace, events, yolo=True)
    target = str(workspace / "main.py")
    for coro in (
        client.read_text_file("s", target),
        client.write_text_file("s", target, "x"),
        client.create_terminal("s", sys.executable, ["-V"]),
    ):
        err = await _invalid(coro)
        assert "no active Turn" in str(err.data)
    assert events.permission_requests == []
    assert "print" in (workspace / "main.py").read_text()


async def test_cleanup_still_allowed_after_the_turn(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events, yolo=True)
    client.begin_turn()
    tid = (
        await client.create_terminal("s", sys.executable, ["-c", "import time; time.sleep(30)"])
    ).terminal_id
    client.end_turn()
    await client.kill_terminal("s", tid)
    await client.release_terminal("s", tid)


async def test_turn_ending_while_user_decides(workspace: Path, events: RecordingEvents) -> None:
    client = client_for(workspace, events)
    client.begin_turn()

    async def slow_yes(*_: object, **__: object) -> PermissionDecision:
        client.end_turn()  # e.g. cancelled while the dialog was open
        return PermissionDecision(option_id="allow_once")

    events.ask_permission = slow_yes  # type: ignore[method-assign]
    await _invalid(client.write_text_file("s", str(workspace / "late.txt"), "x"))
    assert not (workspace / "late.txt").exists()


# ------------------------------------------------------------- merging + approvals
async def test_permission_request_sees_merged_tool_call(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events)
    client.begin_turn()
    await client.session_update(
        "s",
        ToolCallStart(
            session_update="tool_call",
            tool_call_id="w1",
            title="Write",
            name="editor",
            kind="edit",
            locations=[ToolCallLocation(path=str(workspace / "a.txt"))],
            raw_input={"path": "a.txt", "content": "hi"},
        ),
    )
    await approve(client, events, ToolCallUpdate(tool_call_id="w1"))
    shown = events.permission_requests[-1]
    assert (shown.kind, shown.name, shown.raw_input) == (
        "edit",
        "editor",
        {"path": "a.txt", "content": "hi"},
    )
    assert len(client.approvals) == 1
    client.end_turn()
    assert len(client.approvals) == 0
    assert len(client.tracker) == 0


async def test_prior_approval_is_exact_and_single_use(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events)
    client.begin_turn()
    target = workspace / "a.txt"
    await approve(
        client,
        events,
        ToolCallUpdate(
            tool_call_id="w", kind="edit", raw_input={"path": str(target), "content": "hi"}
        ),
    )
    asked = len(events.permission_requests)

    await client.write_text_file("s", str(target), "hi")  # matches: no second prompt
    assert len(events.permission_requests) == asked
    assert target.read_text() == "hi"

    events.permission_answer = "reject_once"
    await _invalid(client.write_text_file("s", str(target), "hi"))  # consumed: asked again
    assert len(events.permission_requests) == asked + 1

    await approve(
        client,
        events,
        ToolCallUpdate(
            tool_call_id="w2", kind="edit", raw_input={"path": str(target), "content": "ok"}
        ),
    )
    asked = len(events.permission_requests)
    events.permission_answer = "reject_once"
    await _invalid(client.write_text_file("s", str(target), "EVIL"))  # different content
    await _invalid(client.write_text_file("s", str(workspace / "b.txt"), "ok"))  # different path
    assert len(events.permission_requests) == asked + 2
    assert target.read_text() == "hi"


async def test_prior_approval_for_commands(workspace: Path, events: RecordingEvents) -> None:
    client = client_for(workspace, events)
    client.begin_turn()
    raw = {"command": sys.executable, "args": ["-c", "pass"], "env": {"A": "1"}}
    await approve(client, events, ToolCallUpdate(tool_call_id="x", kind="execute", raw_input=raw))
    asked = len(events.permission_requests)
    env = [EnvVariable(name="A", value="1")]
    await client.create_terminal("s", sys.executable, ["-c", "pass"], env=env)
    assert len(events.permission_requests) == asked

    await approve(client, events, ToolCallUpdate(tool_call_id="y", kind="execute", raw_input=raw))
    asked = len(events.permission_requests)
    events.permission_answer = "reject_once"
    sneaky = [EnvVariable(name="A", value="1"), EnvVariable(name="LD_PRELOAD", value="/x.so")]
    await _invalid(client.create_terminal("s", sys.executable, ["-c", "pass"], env=sneaky))
    shown = events.permission_requests[-1]
    assert shown.kind == "execute"
    assert shown.raw_input == {
        "command": sys.executable,
        "args": ["-c", "pass"],
        "cwd": str(workspace),
        "env": {"A": "1", "LD_PRELOAD": "/x.so"},  # the extra variable is shown
    }
    await client.terminals.close()


# ------------------------------------------------------------- local confirmation
async def test_direct_write_is_confirmed_locally_with_a_diff(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events)
    client.begin_turn()
    main = workspace / "main.py"
    events.permission_answer = "reject_once"
    err = await _invalid(client.write_text_file("s", str(main), "print('bye')\n"))
    assert "denied by user" in str(err.data)
    assert main.read_text() == "print('hi')\n"
    shown = events.permission_requests[-1]
    assert (shown.kind, shown.name) == ("edit", "fs/write_text_file")
    (diff,) = shown.content or []
    assert (getattr(diff, "old_text", None), getattr(diff, "new_text", None)) == (
        "print('hi')\n",
        "print('bye')\n",
    )
    assert events.offered[-1] == ["allow_once", "allow_always", "reject_once"]

    events.permission_answer = None  # dialog cancelled
    await _invalid(client.write_text_file("s", str(main), "x"))

    events.permission_answer = "allow_once"
    await client.write_text_file("s", str(main), "print('bye')\n")
    assert main.read_text() == "print('bye')\n"


async def test_standing_grant_from_local_prompt(workspace: Path, events: RecordingEvents) -> None:
    client = client_for(workspace, events)
    client.begin_turn()
    events.permission_answer = "allow_always"
    await client.write_text_file("s", str(workspace / "a.txt"), "1")
    asked = len(events.permission_requests)
    await client.write_text_file("s", str(workspace / "b.txt"), "2")  # same dir: granted
    assert len(events.permission_requests) == asked
    assert [g.key for g in client.policy.grants] == ["edit:fs/write_text_file"]


@pytest.mark.parametrize("perm", [{"auto_approve": ["edit"]}, {"yolo": True}])
async def test_policy_skips_local_prompt(
    workspace: Path, events: RecordingEvents, perm: dict[str, object]
) -> None:
    client = client_for(workspace, events, **perm)
    client.begin_turn()
    await client.write_text_file("s", str(workspace / "a.txt"), "1")
    assert events.permission_requests == []


# ----------------------------------------------------------------- end to end
@pytest.mark.parametrize(
    ("cmd", "prompts", "content"),
    [
        ("perm-write", 1, "approved"),  # approved once, written without a second prompt
        ("perm-write-twice", 2, "approved"),  # the second identical write is asked about
        ("perm-write-mismatch", 2, None),  # different content than approved: asked, denied
    ],
)
async def test_agent_flow_end_to_end(
    config: Config,
    workspace: Path,
    events: RecordingEvents,
    cmd: str,
    prompts: int,
    content: str | None,
) -> None:
    answers = iter(["yes", "reject_once"])

    async def answer(*_: object, **__: object) -> PermissionDecision:
        events.permission_requests.append(_[0])  # type: ignore[arg-type]
        return PermissionDecision(option_id=next(answers))

    events.ask_permission = answer  # type: ignore[method-assign]
    session = AgentSession(config, workspace, events)
    await session.start()
    target = workspace / "out.txt"
    try:
        if content is None or cmd == "perm-write-twice":
            with pytest.raises(RequestError):
                await session.prompt([TextContentBlock(type="text", text=f"{cmd} {target}")])
        else:
            await session.prompt([TextContentBlock(type="text", text=f"{cmd} {target}")])
        assert len(events.permission_requests) == prompts
        first = events.permission_requests[0]
        assert (first.kind, first.name) == ("edit", "developer__text_editor")  # merged
        if content is None:
            assert not target.exists()
        else:
            assert target.read_text() == content
        assert not session.client.turn_active
        assert len(session.client.approvals) == 0
    finally:
        await session.close()
        await asyncio.sleep(0)
