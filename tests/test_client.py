from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import EnvVariable, PermissionOption, ToolCallLocation, ToolCallUpdate

from honk.agent.client import HonkClient, PermissionPolicy
from honk.config import Config, FsConfig, PermissionsConfig

if TYPE_CHECKING:
    from tests.conftest import RecordingEvents

OPTS = [
    PermissionOption(option_id="once", name="Allow", kind="allow_once"),
    PermissionOption(option_id="always", name="Always", kind="allow_always"),
    PermissionOption(option_id="no", name="No", kind="reject_once"),
]


W = Path("/w").resolve()  # resolved: on Windows this gains a drive letter


def tc(
    kind: str = "edit", title: str = "t", name: str | None = "tool", paths: list[str] | None = None
) -> ToolCallUpdate:
    locations = [
        ToolCallLocation(path=p) for p in (paths if paths is not None else [str(W / "a.py")])
    ]
    return ToolCallUpdate(tool_call_id="1", kind=kind, title=title, name=name, locations=locations)  # type: ignore[arg-type]


def policy(**kw: object) -> PermissionPolicy:
    return PermissionPolicy(auto_kinds=frozenset(kw.pop("auto", set())), cwd=W, **kw)  # type: ignore[arg-type]


def test_policy_auto_kinds_answer_allow_once() -> None:
    p = policy(auto={"read"})
    assert p.auto_option(tc("read"), OPTS) == "once"
    assert p.auto_option(tc("edit"), OPTS) is None
    assert p.auto_option(tc("read"), OPTS[2:]) is None


def test_policy_never_auto_answers_with_allow_always() -> None:
    """Auto-approval goes out as allow_once; with none offered, ask the user instead."""
    p = policy(auto={"read"}, yolo=True)
    assert p.auto_option(tc("delete"), OPTS) == "once"
    assert p.auto_option(tc("read"), [OPTS[1], OPTS[2]]) is None


def test_record_always_creates_grant_and_sends_allow_once() -> None:
    p = policy()
    assert p.record(tc(), OPTS[0], OPTS) == "once"
    assert len(p.grants) == 0
    assert p.record(tc(), OPTS[1], OPTS) == "once"  # the agent never sees allow_always
    assert [g.key for g in p.grants] == ["edit:tool"]
    assert p.auto_option(tc(), OPTS) == "once"
    assert p.auto_option(tc(name="other"), OPTS) is None
    # Only "always" was offered by the agent: honk still records its grant.
    assert p.record(tc(name="x"), OPTS[1], [OPTS[1]]) == "always"


def test_offerable_hides_always_without_name_or_locations() -> None:
    p = policy()

    def ids(opts: list[PermissionOption]) -> list[str]:
        return [o.option_id for o in opts]

    assert ids(p.offerable(tc(), OPTS)) == ["once", "always", "no"]
    assert ids(p.offerable(tc(name=None), OPTS)) == ["once", "no"]
    assert ids(p.offerable(tc(paths=[]), OPTS)) == ["once", "no"]  # file tool, no locations
    assert ids(p.offerable(tc("execute", paths=[]), OPTS)) == ["once", "always", "no"]


def test_always_notes() -> None:
    p = policy()
    assert p.always_note(tc(name=None)) is None
    note = p.always_note(tc("execute", name="developer__shell", paths=[]))
    assert note is not None
    assert "ANY command" in note
    assert "Turn" in note
    edit_note = p.always_note(tc())
    assert edit_note is not None
    assert f"edit:tool in {W}" in edit_note
    other = p.always_note(tc("fetch", name="web", paths=[]))
    assert other is not None
    assert "this session" in other


async def test_request_permission_flow(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(), workspace, events)
    r = await client.request_permission("s", tc("read"), OPTS)
    assert r.outcome.outcome == "selected"
    assert not events.permission_requests

    events.permission_answer = "always"
    edit = tc("edit", paths=[str(workspace / "src" / "a.py")])
    r = await client.request_permission("s", edit, OPTS)
    assert getattr(r.outcome, "option_id", None) == "once"
    assert events.always_notes[-1] is not None
    # Granted for src/: no prompt the second time there...
    r = await client.request_permission("s", edit, OPTS)
    assert len(events.permission_requests) == 1
    # ...but a different directory prompts again.
    await client.request_permission("s", tc("edit", paths=[str(workspace / "b.py")]), OPTS)
    assert len(events.permission_requests) == 2

    # No name: "Always" isn't offered at all.
    events.permission_answer = "once"
    await client.request_permission("s", tc("execute", name=None), OPTS)
    assert events.offered[-1] == ["once", "no"]
    assert events.always_notes[-1] is None

    events.permission_answer = None
    r = await client.request_permission("s", tc("execute"), OPTS)
    assert r.outcome.outcome == "cancelled"

    # An option the user wasn't shown is treated as cancelled.
    events.permission_answer = "always"
    r = await client.request_permission("s", tc("execute", name=None), OPTS)
    assert r.outcome.outcome == "cancelled"


async def test_execute_grants_end_with_the_turn(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(), workspace, events)
    shell = tc("execute", name="developer__shell", paths=[])
    client.begin_turn()
    events.permission_answer = "always"
    await client.request_permission("s", shell, OPTS)
    await client.request_permission("s", shell, OPTS)
    assert len(events.permission_requests) == 1  # granted for the rest of the Turn
    client.end_turn()
    assert not client.turn_active
    assert len(client.policy.grants) == 0
    client.begin_turn()
    await client.request_permission("s", shell, OPTS)
    assert len(events.permission_requests) == 2  # asked again in the next Turn


async def test_fs_read_write(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(), workspace, events)
    client.begin_turn()
    events.permission_answer = "allow_once"
    target = workspace / "sub" / "new.txt"
    await client.write_text_file("s", str(target), "a\nb\nc\nd\n")
    assert events.written == [target]
    assert (await client.read_text_file("s", str(target))).content == "a\nb\nc\nd\n"
    assert (await client.read_text_file("s", str(target), line=2, limit=2)).content == "b\nc\n"
    assert (await client.read_text_file("s", str(target), line=3)).content == "c\nd\n"


async def test_fs_errors(workspace: Path, events: RecordingEvents, tmp_path: Path) -> None:
    client = HonkClient(Config(), workspace, events)
    client.begin_turn()
    events.permission_answer = "allow_once"
    with pytest.raises(RequestError):
        await client.read_text_file("s", "relative.txt")
    with pytest.raises(RequestError):
        await client.read_text_file("s", str(tmp_path / "outside.txt"))
    with pytest.raises(RequestError):
        await client.read_text_file("s", str(workspace / "missing.txt"))
    with pytest.raises(RequestError):
        await client.read_text_file("s", str(workspace))  # directory
    with pytest.raises(RequestError):
        await client.write_text_file("s", str(workspace / "main.py" / "x"), "nope")

    outside = tmp_path / "outside.txt"
    outside.write_text("ok")
    lax = HonkClient(Config(fs=FsConfig(allow_outside_workspace=True)), workspace, events)
    lax.begin_turn()
    assert (await lax.read_text_file("s", str(outside))).content == "ok"


async def test_terminal_methods(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(permissions=PermissionsConfig(yolo=True)), workspace, events)
    client.begin_turn()
    r = await client.create_terminal(
        "s",
        sys.executable,
        ["-c", "import os; print(os.environ['X'])"],
        env=[EnvVariable(name="X", value="42")],
        cwd=str(workspace),
    )
    tid = r.terminal_id
    assert events.terminals
    exit_ = await client.wait_for_terminal_exit("s", tid)
    assert exit_.exit_code == 0
    out = await client.terminal_output("s", tid)
    assert out.output.strip() == "42"
    assert out.exit_status is not None
    await client.kill_terminal("s", tid)
    await client.release_terminal("s", tid)
    with pytest.raises(RequestError):
        await client.terminal_output("s", tid)
    with pytest.raises(RequestError):
        await client.release_terminal("s", tid)
    with pytest.raises(RequestError):
        await client.create_terminal("s", "/definitely/not/a/binary")


async def test_ext(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(), workspace, events)
    with pytest.raises(RequestError):
        await client.ext_method("_x", {})
    await client.ext_notification("_x", {})
    client.on_connect(None)  # type: ignore[arg-type]
    assert client.agent is None
