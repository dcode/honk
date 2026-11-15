from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import EnvVariable, PermissionOption, ToolCallUpdate

from honk.agent.client import HonkClient, PermissionPolicy
from honk.config import Config, FsConfig, PermissionsConfig

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import RecordingEvents

OPTS = [
    PermissionOption(option_id="once", name="Allow", kind="allow_once"),
    PermissionOption(option_id="always", name="Always", kind="allow_always"),
    PermissionOption(option_id="no", name="No", kind="reject_once"),
]


def tc(kind: str = "edit", title: str = "t") -> ToolCallUpdate:
    return ToolCallUpdate(tool_call_id="1", kind=kind, title=title)  # type: ignore[arg-type]


def test_policy_auto_kinds() -> None:
    p = PermissionPolicy(auto_kinds=frozenset({"read"}))
    assert p.auto_option(tc("read"), OPTS) == "once"
    assert p.auto_option(tc("edit"), OPTS) is None
    assert p.auto_option(tc("read"), OPTS[2:]) is None


def test_policy_always_and_yolo() -> None:
    p = PermissionPolicy(auto_kinds=frozenset())
    p.remember(tc(), OPTS[0])
    assert p.auto_option(tc(), OPTS) is None
    p.remember(tc(), OPTS[1])
    assert p.auto_option(tc(), OPTS) == "once"
    assert p.auto_option(tc(title="other"), OPTS) is None
    p.yolo = True
    assert p.auto_option(tc("delete"), OPTS) == "once"
    assert p.auto_option(tc(), [OPTS[1]]) == "always"


async def test_request_permission_flow(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(), workspace, events)
    r = await client.request_permission("s", tc("read"), OPTS)
    assert r.outcome.outcome == "selected"
    assert not events.permission_requests

    events.permission_answer = "always"
    r = await client.request_permission("s", tc("edit"), OPTS)
    assert getattr(r.outcome, "option_id", None) == "always"
    # remembered: no prompt the second time
    r = await client.request_permission("s", tc("edit"), OPTS)
    assert len(events.permission_requests) == 1

    events.permission_answer = None
    r = await client.request_permission("s", tc("execute"), OPTS)
    assert r.outcome.outcome == "cancelled"


async def test_fs_read_write(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(), workspace, events)
    target = workspace / "sub" / "new.txt"
    await client.write_text_file("s", str(target), "a\nb\nc\nd\n")
    assert events.written == [target]
    assert (await client.read_text_file("s", str(target))).content == "a\nb\nc\nd\n"
    assert (await client.read_text_file("s", str(target), line=2, limit=2)).content == "b\nc\n"
    assert (await client.read_text_file("s", str(target), line=3)).content == "c\nd\n"


async def test_fs_errors(workspace: Path, events: RecordingEvents, tmp_path: Path) -> None:
    client = HonkClient(Config(), workspace, events)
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
    assert (await lax.read_text_file("s", str(outside))).content == "ok"


async def test_terminal_methods(workspace: Path, events: RecordingEvents) -> None:
    client = HonkClient(Config(permissions=PermissionsConfig(yolo=True)), workspace, events)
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
