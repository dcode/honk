from __future__ import annotations

import asyncio
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import EnvVariable, PermissionOption, ToolCallLocation, ToolCallUpdate

from honk.agent.client import HonkClient, PermissionPolicy
from honk.agent.files import CHUNK_CHARS, READ_LIMIT_BYTES, file_kind, read_text_slice
from honk.agent.terminals import OUTPUT_LIMIT_MAX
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


# ------------------------------------------------- fs/read_text_file caps (#9, VULN-07)
INVALID_PARAMS = -32602
RESOURCE_NOT_FOUND = -32002


async def _read_error(client: HonkClient, path: str, **kw: int) -> RequestError:
    with pytest.raises(RequestError) as info:
        await client.read_text_file("s", path, **kw)  # type: ignore[arg-type]
    return info.value


def _reader(workspace: Path, events: RecordingEvents, **fs: bool) -> HonkClient:
    client = HonkClient(Config(fs=FsConfig(**fs)), workspace, events)
    client.begin_turn()
    return client


async def test_read_missing_is_resource_not_found(workspace: Path, events: RecordingEvents) -> None:
    client = _reader(workspace, events)
    err = await _read_error(client, str(workspace / "missing.txt"))
    assert err.code == RESOURCE_NOT_FOUND
    err = await _read_error(client, str(workspace / "main.py" / "below-a-file"))
    assert err.code == RESOURCE_NOT_FOUND


async def test_read_directory_is_invalid_params(workspace: Path, events: RecordingEvents) -> None:
    (workspace / "pkg").mkdir()
    err = await _read_error(_reader(workspace, events), str(workspace / "pkg"))
    assert err.code == INVALID_PARAMS
    assert "not a regular file (directory)" in str(err.data)


@pytest.mark.skipif(sys.platform == "win32", reason="no FIFOs on Windows")
async def test_read_fifo_is_rejected_without_opening(
    workspace: Path, events: RecordingEvents
) -> None:
    import os

    fifo = workspace / "pipe"
    os.mkfifo(fifo)
    # Opening a FIFO for reading blocks until a writer appears: if honk opened it, this
    # would hang, so a timeout turns a regression into a failure rather than a stuck run.
    async with asyncio.timeout(5):
        err = await _read_error(_reader(workspace, events), str(fifo))
    assert err.code == INVALID_PARAMS
    assert "not a regular file (FIFO)" in str(err.data)


@pytest.mark.skipif(sys.platform == "win32", reason="no /dev/null device node on Windows")
async def test_read_device_is_rejected(workspace: Path, events: RecordingEvents) -> None:
    client = _reader(workspace, events, allow_outside_workspace=True)
    err = await _read_error(client, "/dev/null")
    assert err.code == INVALID_PARAMS
    assert "not a regular file (device)" in str(err.data)


def _big_file(workspace: Path) -> tuple[Path, list[str]]:
    """A ~2.4 MB file of numbered lines with mixed line endings (the lines as read: "\\n")."""
    lines = [f"line {i:06d} {'é' * 40}" + ("\r\n" if i % 3 == 0 else "\n") for i in range(30_000)]
    path = workspace / "big.txt"
    path.write_bytes("".join(lines).encode())
    assert path.stat().st_size > 2 * READ_LIMIT_BYTES
    return path, [line.replace("\r\n", "\n") for line in lines]


async def test_read_large_file_in_pages(workspace: Path, events: RecordingEvents) -> None:
    path, lines = _big_file(workspace)
    client = _reader(workspace, events)
    pages: list[str] = []
    for start in range(1, len(lines) + 1, 5_000):
        resp = await client.read_text_file("s", str(path), line=start, limit=5_000)
        assert len(resp.content.encode()) <= READ_LIMIT_BYTES
        pages.append(resp.content)
    assert "".join(pages) == "".join(lines)
    tail = await client.read_text_file("s", str(path), line=29_999)
    assert tail.content == "".join(lines[-2:])
    past_end = await client.read_text_file("s", str(path), line=40_000, limit=10)
    assert past_end.content == ""


async def test_oversized_slice_asks_to_paginate(workspace: Path, events: RecordingEvents) -> None:
    path, _ = _big_file(workspace)
    client = _reader(workspace, events)
    whole = await _read_error(client, str(path))
    assert whole.code == INVALID_PARAMS
    assert "1,000,000 bytes" in str(whole.data)
    assert "`line` and `limit`" in str(whole.data)
    sliced = await _read_error(client, str(path), line=100, limit=20_000)
    assert sliced.code == INVALID_PARAMS
    assert "from line 100" in str(sliced.data)


async def test_single_oversized_line_cannot_be_paginated(
    workspace: Path, events: RecordingEvents
) -> None:
    path = workspace / "one-line.min.js"
    path.write_text("x" * (READ_LIMIT_BYTES + 1))
    err = await _read_error(_reader(workspace, events), str(path), line=1, limit=1)
    assert err.code == INVALID_PARAMS
    assert "line 1 alone" in str(err.data)


async def test_read_slice_line_endings_and_invalid_utf8(
    workspace: Path, events: RecordingEvents
) -> None:
    path = workspace / "mixed.txt"
    path.write_bytes(b"a\r\nb\rc\n\xff\xfe\nlast")
    client = _reader(workspace, events)
    # Every line ending comes back as "\n", as with universal newlines before #9.
    assert (await client.read_text_file("s", str(path))).content == "a\nb\nc\n��\nlast"
    assert (await client.read_text_file("s", str(path), line=2, limit=2)).content == "b\nc\n"
    assert (await client.read_text_file("s", str(path), line=5)).content == "last"
    assert (await client.read_text_file("s", str(path), limit=0)).content == ""


def test_read_text_slice_crlf_split_across_chunks(tmp_path: Path) -> None:
    path = tmp_path / "crlf.txt"
    # A "\r\n" straddling a chunk boundary is still one line ending.
    path.write_bytes(b"x" * (CHUNK_CHARS - 1) + b"\r\nnext\r\n")
    assert read_text_slice(path, line=2, limit=1) == "next\n"
    assert read_text_slice(path, line=1, limit=1) == "x" * (CHUNK_CHARS - 1) + "\n"


# ------------------------------------------------ terminal/create clamp (#9, VULN-07)
@pytest.mark.parametrize(
    ("requested", "expected"),
    [(None, OUTPUT_LIMIT_MAX), (10**12, OUTPUT_LIMIT_MAX), (4096, 4096), (0, OUTPUT_LIMIT_MAX)],
)
async def test_terminal_output_limit_is_clamped(
    workspace: Path, events: RecordingEvents, requested: int | None, expected: int
) -> None:
    client = HonkClient(Config(permissions=PermissionsConfig(yolo=True)), workspace, events)
    client.begin_turn()
    tid = (
        await client.create_terminal(
            "s", sys.executable, ["-c", "pass"], output_byte_limit=requested
        )
    ).terminal_id
    assert client.terminals.get(tid).byte_limit == expected
    await client.release_terminal("s", tid)


@pytest.mark.parametrize(
    ("mode", "kind"),
    [
        (stat.S_IFREG, "regular file"),
        (stat.S_IFDIR, "directory"),
        (stat.S_IFIFO, "FIFO"),
        (stat.S_IFSOCK, "socket"),
        (stat.S_IFCHR, "device"),
        (stat.S_IFBLK, "device"),
        (0, "special file"),
    ],
)
def test_file_kind(mode: int, kind: str) -> None:
    assert file_kind(mode) == kind
