"""What the permission dialog shows (#6, ADR-0001: what's approved is what's shown).

Pure functions so the security-relevant parts are testable without a UI:

* nothing is truncated;
* the exact input (``raw_input``) and its effect (a unified diff for edits) come
  **before** the agent-supplied title, which is labelled as the agent's description;
* invisible or terminal-affecting characters (control codes, ANSI escapes,
  bidi overrides) are made visible instead of being rendered, so a payload can't
  hide or reorder text;
* diffs computed against disk only read regular files up to a size cap, so a path
  like a FIFO or ``/dev/zero`` can't hang the dialog;
* every requested environment variable is listed, Dangerous Variables marked, with a
  changed ``PATH`` shown entry by entry (#12).
"""

from __future__ import annotations

import difflib
import json
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from rich.text import Text

if TYPE_CHECKING:
    from collections.abc import Mapping

    from acp.schema import ToolCallUpdate

from honk.agent.approvals import CONTENT_KEYS, PATH_KEYS, REPLACE_KEYS
from honk.agent.envvars import dangerous_env, inherited_value, is_lookup_name, raw_env

MAX_DIFF_SOURCE_BYTES = 2 * 1024 * 1024


def visible(text: str) -> str:
    """Make characters that could hide or rewrite text visible.

    Control characters (except newline and tab) and Unicode format characters
    (category Cf: bidi overrides, zero-width joiners, ...) become ``⟨U+XXXX⟩``.
    """
    out: list[str] = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif unicodedata.category(ch) in ("Cc", "Cf"):
            out.append(f"⟨U+{ord(ch):04X}⟩")
        else:
            out.append(ch)
    return "".join(out)


NO_EOL = "\\ No newline at end of file\n"


def _diff_lines(text: str) -> list[str]:
    """Lines for difflib; a final line without a newline gets git's marker.

    Without this, difflib glues a changed last line onto the next one
    (``-x+y``), and a newline-only change would vanish from the diff.
    """
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n" + NO_EOL
    return lines


def unified_diff(path: str, old: str | None, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            _diff_lines(old or ""),
            _diff_lines(new),
            fromfile=f"a/{path}" if old is not None else "/dev/null",
            tofile=f"b/{path}",
            n=3,
        )
    )


@dataclass(frozen=True, slots=True)
class EditPreview:
    path: str
    diff: str
    source: str
    """``agent`` (diff block from the agent) or ``disk`` (computed by honk)."""
    note: str | None = None


def _first_str(data: Mapping[str, object], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str):
            return value
    return None


def _read_for_diff(path: Path) -> tuple[str | None, str | None]:
    """Current file text, or None for a new file. Second item is a note on failure."""
    try:
        if not path.exists():
            return None, None
        if not path.is_file():
            return None, "not a regular file; showing the new content only"
        if path.stat().st_size > MAX_DIFF_SOURCE_BYTES:
            return None, "file too large to diff; showing the new content only"
        return path.read_text(encoding="utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"could not read the current file ({exc.strerror or exc}); new content only"


def _disk_preview(raw: object, cwd: Path) -> EditPreview | None:
    if not isinstance(raw, dict):
        return None
    data = cast("dict[str, object]", raw)
    raw_path = _first_str(data, PATH_KEYS)
    if raw_path is None:
        return None
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = cwd / path
    current, note = _read_for_diff(path)

    new = _first_str(data, CONTENT_KEYS)
    if new is None:
        for old_key, new_key in REPLACE_KEYS:
            old_str, new_str = data.get(old_key), data.get(new_key)
            if isinstance(old_str, str) and isinstance(new_str, str):
                if current is not None and current.count(old_str) == 1:
                    new = current.replace(old_str, new_str, 1)
                else:
                    # Can't place it in the file; show the replacement itself.
                    return EditPreview(
                        path=raw_path,
                        diff=unified_diff(raw_path, old_str, new_str),
                        source="disk",
                        note=note or "replacement shown on its own: not found exactly once",
                    )
                break
    if new is None:
        return None
    return EditPreview(raw_path, unified_diff(raw_path, current, new), "disk", note)


def edit_previews(tool_call: ToolCallUpdate, cwd: Path) -> list[EditPreview]:
    previews = [
        EditPreview(item.path, unified_diff(item.path, item.old_text, item.new_text), "agent")
        for item in tool_call.content or []
        if getattr(item, "type", None) == "diff"
    ]
    if previews or tool_call.kind != "edit":
        return previews
    preview = _disk_preview(tool_call.raw_input, cwd)
    return [preview] if preview else []


def _raw_input_text(raw: Any) -> str:
    try:
        # ensure_ascii=False keeps text readable; visible() handles anything sneaky.
        return json.dumps(raw, indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(raw)


def _append_diff(out: Text, diff: str) -> None:
    for line in diff.splitlines(keepends=True):
        style = ""
        if line.startswith(("+++", "---")):
            style = "bold"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        elif line.startswith("@@"):
            style = "cyan"
        out.append(visible(line), style=style)
    if diff and not diff.endswith("\n"):
        out.append("\n")


def _append_env(out: Text, env: list[tuple[str, str]]) -> None:
    """Every requested variable; Dangerous Variables marked, PATH changes itemized (#12)."""
    flagged = set(dangerous_env(env))
    out.append(f"\nEnvironment overrides ({len(env)})\n", style="bold underline")
    for name, value in env:
        old = inherited_value(name)
        line = f"{'⚠ ' if name in flagged else '  '}{visible(name)}={visible(value)}"
        out.append(line, style="bold red" if name in flagged else "")
        out.append(f"  ({'new' if old is None else 'replaces the inherited value'})\n", "dim")
        if is_lookup_name(name) and old is not None and old != value:
            before, after = old.split(os.pathsep), value.split(os.pathsep)
            for entry in after:
                if entry not in before:
                    out.append(f"      + {visible(entry)}\n", style="green")
            for entry in before:
                if entry not in after:
                    out.append(f"      - {visible(entry)}\n", style="red")


def build_detail(tool_call: ToolCallUpdate, cwd: Path) -> Text:
    out = Text()
    if tool_call.raw_input is not None:
        out.append("Input (exactly as sent by the agent)\n", style="bold underline")
        out.append(visible(_raw_input_text(tool_call.raw_input)) + "\n", style="")
    if env := raw_env(tool_call.raw_input):
        _append_env(out, env)
    for preview in edit_previews(tool_call, cwd):
        origin = "from the agent" if preview.source == "agent" else "computed by honk against disk"
        out.append(f"\nChange to {visible(preview.path)} ({origin})\n", style="bold underline")
        if preview.note:
            out.append(f"note: {preview.note}\n", style="yellow")
        _append_diff(out, preview.diff or "(no changes)\n")
    if tool_call.raw_input is None and not out:
        out.append("The agent sent no input details for this tool call.\n", style="yellow")

    title = tool_call.title or tool_call.name or tool_call.tool_call_id
    out.append("\nAgent's description: ", style="dim")
    out.append(visible(title) + "\n", style="bold")
    if tool_call.kind:
        out.append(f"kind: {tool_call.kind}\n", style="dim")
    for loc in tool_call.locations or []:
        out.append(f"  {visible(loc.path)}{f':{loc.line}' if loc.line else ''}\n", style="cyan")
    return out
