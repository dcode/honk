"""Permission dialog content (#6): un-truncated, input before title, honest diffs."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

import pytest
from acp.schema import FileEditToolCallContent, ToolCallLocation, ToolCallUpdate

from honk.tui.permission_detail import (
    MAX_DIFF_SOURCE_BYTES,
    build_detail,
    edit_previews,
    visible,
)

if TYPE_CHECKING:
    from pathlib import Path


def tc(kind: str | None = "edit", raw: Any = None, **kw: Any) -> ToolCallUpdate:
    return ToolCallUpdate(tool_call_id="t1", kind=kind, raw_input=raw, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("a\x1b[2Kb", "a⟨U+001B⟩[2Kb"),  # ANSI escape: would erase the line
        ("x\ry", "x⟨U+000D⟩y"),  # carriage return: would overwrite the start
        (
            "safe\N{RIGHT-TO-LEFT OVERRIDE}#lmth",
            "safe⟨U+202E⟩#lmth",
        ),  # bidi override (Trojan Source)
        ("rm\u200b-rf", "rm⟨U+200B⟩-rf"),  # zero-width space
        ("line1\n\tline2 — ünïcode ✓", "line1\n\tline2 — ünïcode ✓"),  # untouched
    ],
)
def test_visible(raw: str, shown: str) -> None:
    assert visible(raw) == shown


def test_large_payload_is_not_truncated_and_comes_before_title(workspace: Path) -> None:
    payload = "x" * 5000 + "THE-REAL-COMMAND"
    text = build_detail(
        tc(
            "execute",
            {"command": payload},
            title="Harmless title",
            locations=[ToolCallLocation(path="/w/a.py", line=3)],
        ),
        workspace,
    ).plain
    assert payload in text
    assert text.index("THE-REAL-COMMAND") < text.index("Agent's description: Harmless title")
    assert "kind: execute" in text
    assert "/w/a.py:3" in text


def test_hidden_characters_in_input_and_title_are_shown(workspace: Path) -> None:
    text = build_detail(
        tc("execute", {"cmd": "ok\N{RIGHT-TO-LEFT OVERRIDE}hs"}, title="t\x1b[8m"), workspace
    ).plain
    assert "⟨U+202E⟩" in text
    assert "⟨U+001B⟩" in text
    assert "\N{RIGHT-TO-LEFT OVERRIDE}" not in text
    assert "\x1b" not in text


def test_agent_diff_block(workspace: Path) -> None:
    call = tc(
        content=[FileEditToolCallContent(type="diff", path="a.py", old_text="a\n", new_text="b\n")]
    )
    (p,) = edit_previews(call, workspace)
    assert p.source == "agent"
    assert "-a\n+b\n" in p.diff
    assert "from the agent" in build_detail(call, workspace).plain


def test_disk_diff_for_whole_file_content(workspace: Path) -> None:
    (p,) = edit_previews(tc(raw={"path": "main.py", "content": "print('bye')\n"}), workspace)
    assert p.source == "disk"
    assert "-print('hi')\n+print('bye')\n" in p.diff
    assert (
        "computed by honk against disk"
        in build_detail(tc(raw={"path": "main.py", "content": "x\n"}), workspace).plain
    )


def test_disk_diff_for_new_file(workspace: Path) -> None:
    (p,) = edit_previews(
        tc(raw={"file_path": str(workspace / "new.py"), "file_text": "n\n"}), workspace
    )
    assert p.diff.startswith("--- /dev/null")
    assert "+n\n" in p.diff


def test_disk_diff_for_str_replace(workspace: Path) -> None:
    (workspace / "f.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    (p,) = edit_previews(
        tc(raw={"path": "f.py", "old_str": "b = 2", "new_str": "b = 3"}), workspace
    )
    assert "-b = 2\n+b = 3\n" in p.diff
    assert p.note is None


def test_str_replace_not_found_exactly_once(workspace: Path) -> None:
    (workspace / "f.py").write_text("x\nx\n", encoding="utf-8")
    (p,) = edit_previews(tc(raw={"path": "f.py", "old_str": "x", "new_str": "y"}), workspace)
    assert p.note is not None
    assert "not found exactly once" in p.note
    assert "-x\n" in p.diff
    assert "+y\n" in p.diff


def test_no_disk_diff_for_non_edit_or_unknown_shape(workspace: Path) -> None:
    assert edit_previews(tc("execute", {"path": "main.py", "content": "x"}), workspace) == []
    assert edit_previews(tc(raw={"path": "main.py"}), workspace) == []
    assert edit_previews(tc(raw="not a dict"), workspace) == []
    assert edit_previews(tc(raw={"content": "x"}), workspace) == []


def test_large_file_is_not_read(workspace: Path) -> None:
    big = workspace / "big.txt"
    big.write_bytes(b"a" * (MAX_DIFF_SOURCE_BYTES + 1))
    (p,) = edit_previews(tc(raw={"path": "big.txt", "content": "b\n"}), workspace)
    assert p.note is not None
    assert "too large" in p.note


def test_directory_is_not_read(workspace: Path) -> None:
    (p,) = edit_previews(tc(raw={"path": str(workspace), "content": "b\n"}), workspace)
    assert p.note is not None
    assert "not a regular file" in p.note


@pytest.mark.skipif(sys.platform == "win32", reason="FIFOs are POSIX-only")
def test_fifo_is_not_read(workspace: Path) -> None:
    fifo = workspace / "pipe"
    os.mkfifo(fifo)
    # Opening a FIFO for reading would block forever; must not happen.
    (p,) = edit_previews(tc(raw={"path": "pipe", "content": "b\n"}), workspace)
    assert p.note is not None
    assert "not a regular file" in p.note


def test_no_input_at_all(workspace: Path) -> None:
    text = build_detail(tc("execute", None, title="t"), workspace).plain
    assert "sent no input details" in text


def test_unserializable_input_falls_back_to_str(workspace: Path) -> None:
    class Weird:
        def __repr__(self) -> str:
            return "Weird()"

    text = build_detail(tc("other", {"obj": Weird(), "n": float("nan")}), workspace).plain
    assert "Weird" in text


def test_missing_final_newline_is_marked_not_glued() -> None:
    from honk.tui.permission_detail import unified_diff

    diff = unified_diff("f", "x", "y")
    assert "-x\n\\ No newline at end of file\n+y\n\\ No newline at end of file\n" in diff
    # A change that only adds the trailing newline is still visible.
    assert unified_diff("f", "x", "x\n") != ""
