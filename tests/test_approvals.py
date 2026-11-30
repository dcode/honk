"""Tool-call tracking and Prior Approval targets (#11): pure parts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from acp.schema import FileEditToolCallContent, ToolCallProgress, ToolCallStart, ToolCallUpdate

from honk.agent.approvals import (
    EditTarget,
    PriorApprovals,
    ToolCallTracker,
    current_text,
    exec_target,
    targets_for,
)

if TYPE_CHECKING:
    from pathlib import Path


def tc(kind: str | None, raw: Any = None, **kw: Any) -> ToolCallUpdate:
    return ToolCallUpdate(tool_call_id="t", kind=kind, raw_input=raw, **kw)  # type: ignore[arg-type]


def test_edit_targets(workspace: Path) -> None:
    main = workspace / "main.py"
    assert targets_for(tc("edit", {"path": "main.py", "content": "x"}), workspace) == [
        EditTarget(main, "x")
    ]
    # str_replace: the target is the whole file after the replacement.
    assert targets_for(
        tc("edit", {"file_path": str(main), "old_str": "hi", "new_str": "bye"}), workspace
    ) == [EditTarget(main, "print('bye')\n")]
    # Ambiguous or unplaceable replacements cover nothing.
    assert (
        targets_for(tc("edit", {"path": "main.py", "old_str": "zz", "new_str": "y"}), workspace)
        == []
    )
    # Diff blocks count too, without duplicates.
    diff = FileEditToolCallContent(type="diff", path="main.py", old_text=None, new_text="x")
    call = tc("edit", {"path": "main.py", "content": "x"}, content=[diff])
    assert targets_for(call, workspace) == [EditTarget(main, "x")]
    assert targets_for(tc("edit", {"content": "x"}), workspace) == []
    assert targets_for(tc("edit", "not a dict"), workspace) == []


def test_exec_targets(workspace: Path) -> None:
    raw = {"command": "ls", "args": ["-la"], "cwd": "sub", "env": {"B": "2", "A": "1"}}
    assert targets_for(tc("execute", raw), workspace) == [
        exec_target("ls", ["-la"], workspace / "sub", [("A", "1"), ("B", "2")])
    ]
    as_list = {"command": "ls", "env": [{"name": "A", "value": "1"}]}
    assert targets_for(tc("execute", as_list), workspace) == [
        exec_target("ls", None, workspace, [("A", "1")])
    ]
    # Shapes honk can't match exactly cover nothing (so the call will be asked about).
    for bad in (
        {"command": ["ls"]},
        {"command": "ls", "args": "-la"},
        {"command": "ls", "args": [1]},
        {"command": "ls", "cwd": 3},
        {"command": "ls", "env": {"A": 1}},
        {"command": "ls", "env": [{"name": "A"}]},
        {"command": "ls", "env": ["A=1"]},
        {"command": "ls", "env": "A=1"},
    ):
        assert targets_for(tc("execute", bad), workspace) == [], bad
    # Edits aren't inferred from execute calls and vice versa.
    assert targets_for(tc("execute", {"path": "a", "content": "b"}), workspace) == []
    assert targets_for(tc("read", {"command": "ls"}), workspace) == []


def test_tracker_merges_newer_non_null_fields() -> None:
    tracker = ToolCallTracker()
    tracker.observe(
        ToolCallStart(
            session_update="tool_call",
            tool_call_id="t",
            title="Old",
            name="editor",
            kind="edit",
            raw_input={"path": "a"},
        )
    )
    tracker.observe(
        ToolCallProgress(session_update="tool_call_update", tool_call_id="t", title="New")
    )
    merged = tracker.merged(ToolCallUpdate(tool_call_id="t", status="pending"))
    assert (merged.title, merged.name, merged.kind, merged.raw_input, merged.status) == (
        "New",
        "editor",
        "edit",
        {"path": "a"},
        "pending",
    )
    unknown = ToolCallUpdate(tool_call_id="other", title="x")
    assert tracker.merged(unknown) is unknown
    assert len(tracker) == 1
    tracker.clear()
    assert len(tracker) == 0


def test_prior_approvals_are_single_use(workspace: Path) -> None:
    approvals = PriorApprovals()
    target = EditTarget(workspace / "a", "x")
    approvals.add([target, target])
    assert len(approvals) == 2
    assert approvals.consume(target)
    assert approvals.consume(target)
    assert not approvals.consume(target)
    approvals.add([exec_target("ls", [], workspace)])
    assert not approvals.consume(exec_target("ls", ["-la"], workspace))
    approvals.clear()
    assert len(approvals) == 0


def test_current_text(workspace: Path, tmp_path: Path) -> None:
    assert current_text(workspace / "main.py") == "print('hi')\n"
    assert current_text(workspace / "missing") is None
    assert current_text(workspace) is None
    binary = tmp_path / "b"
    binary.write_bytes(b"\xff\xfe")
    assert current_text(binary) is None


@pytest.mark.parametrize("args", [None, []])
def test_exec_target_normalizes(workspace: Path, args: list[str] | None) -> None:
    assert exec_target("ls", args, workspace, [("B", "2"), ("A", "1")]) == exec_target(
        "ls", (), workspace, [("A", "1"), ("B", "2")]
    )
