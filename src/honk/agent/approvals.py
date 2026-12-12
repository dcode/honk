"""Tool-call tracking and Prior Approvals (#11, ADR-0001).

ACP's ``fs/write_text_file`` and ``terminal/create`` carry no ``toolCallId``, so honk
can't tell which permission request, if any, covered a call. Instead:

* :class:`ToolCallTracker` merges ``tool_call`` / ``tool_call_update`` fields by id
  during a Turn, so a ``session/request_permission`` is judged (and shown) with
  everything the agent has said about that call, not just the request's subset.
* When the user approves a request, honk records a **Prior Approval** of the exact
  effect: ``(resolved path, new text)`` for an edit, ``(command, args, resolved cwd,
  env)`` for a command. One client RPC with exactly that effect may then proceed
  without a second prompt. Anything else is authorized afresh.

Both are Turn-scoped and cleared when the Turn ends.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from acp.schema import ToolCallUpdate

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from acp.schema import ToolCallProgress, ToolCallStart

# Where tool inputs commonly put the file and its new content (also used by the
# permission dialog to compute a diff).
PATH_KEYS = ("path", "file_path", "filepath", "file", "filename", "target_file")
CONTENT_KEYS = ("content", "new_text", "newText", "file_text", "new_content", "text")
REPLACE_KEYS = (("old_str", "new_str"), ("old_string", "new_string"), ("oldText", "newText"))

# Further input keys naming a file: sources and destinations of moves/copies, and lists.
EXTRA_PATH_KEYS = (
    "source", "src", "from", "old_path", "source_path", "from_path",
    "destination", "dest", "new_path", "new_file_path", "to", "target",
)  # fmt: skip
PATH_LIST_KEYS = ("paths", "files", "file_paths")

MERGED_FIELDS = ("title", "name", "kind", "status", "content", "locations", "raw_input")
MAX_READ_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class EditTarget:
    path: Path
    new_text: str


@dataclass(frozen=True, slots=True)
class ExecTarget:
    command: str
    args: tuple[str, ...]
    cwd: Path
    env: tuple[tuple[str, str], ...]


type Target = EditTarget | ExecTarget


def _resolve(raw: str, cwd: Path) -> Path:
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else cwd / p).resolve()


def normalize_env(env: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(env))


def exec_target(
    command: str,
    args: Iterable[str] | None,
    cwd: Path,
    env: Iterable[tuple[str, str]] = (),
) -> ExecTarget:
    return ExecTarget(command, tuple(args or ()), cwd.resolve(), normalize_env(env))


def _first_str(data: Mapping[str, object], keys: Iterable[str]) -> str | None:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str):
            return value
    return None


def current_text(path: Path) -> str | None:
    """A regular file's text (≤ 2 MB, UTF-8), else None. Never blocks on FIFOs."""
    try:
        if path.is_file() and path.stat().st_size <= MAX_READ_BYTES:
            return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _edit_from_raw(data: Mapping[str, object], cwd: Path) -> EditTarget | None:
    raw_path = _first_str(data, PATH_KEYS)
    if raw_path is None:
        return None
    path = _resolve(raw_path, cwd)
    new = _first_str(data, CONTENT_KEYS)
    if new is None:
        for old_key, new_key in REPLACE_KEYS:
            old_str, new_str = data.get(old_key), data.get(new_key)
            if isinstance(old_str, str) and isinstance(new_str, str):
                current = current_text(path)
                if current is not None and current.count(old_str) == 1:
                    new = current.replace(old_str, new_str, 1)
                break
    return EditTarget(path, new) if new is not None else None


def _env_pairs(value: object) -> list[tuple[str, str]] | None:
    if value is None:
        return []
    if isinstance(value, dict):
        items = cast("dict[object, object]", value).items()
        if all(isinstance(k, str) and isinstance(v, str) for k, v in items):
            return [(cast("str", k), cast("str", v)) for k, v in items]
        return None
    if isinstance(value, list):
        pairs: list[tuple[str, str]] = []
        for item in cast("list[object]", value):
            if not isinstance(item, dict):
                return None
            entry = cast("dict[str, object]", item)
            name, val = entry.get("name"), entry.get("value")
            if not isinstance(name, str) or not isinstance(val, str):
                return None
            pairs.append((name, val))
        return pairs
    return None


def _exec_from_raw(data: Mapping[str, object], cwd: Path) -> ExecTarget | None:
    command = data.get("command")
    if not isinstance(command, str):
        return None
    args = data.get("args")
    if args is not None and not (
        isinstance(args, list) and all(isinstance(a, str) for a in cast("list[object]", args))
    ):
        return None
    raw_cwd = data.get("cwd")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        return None
    env = _env_pairs(data.get("env"))
    if env is None:
        return None
    return exec_target(
        command,
        cast("list[str] | None", args),
        _resolve(raw_cwd, cwd) if raw_cwd else cwd,
        env,
    )


def targets_for(tool_call: ToolCallUpdate, cwd: Path) -> list[Target]:
    """The exact effects an approved tool call covers (possibly none)."""
    targets: list[Target] = [
        EditTarget(_resolve(item.path, cwd), item.new_text)
        for item in tool_call.content or []
        if getattr(item, "type", None) == "diff"
    ]
    raw = tool_call.raw_input
    if isinstance(raw, dict):
        data = cast("dict[str, object]", raw)
        if tool_call.kind == "execute":
            if (target := _exec_from_raw(data, cwd)) is not None:
                targets.append(target)
        elif (
            tool_call.kind in ("edit", None)
            and (edit := _edit_from_raw(data, cwd)) is not None
            and edit not in targets
        ):
            targets.append(edit)
    return targets


def call_paths(tool_call: ToolCallUpdate, cwd: Path) -> list[Path]:
    """Every file path a tool call names: locations, diffs and path-like input fields."""
    raws = [loc.path for loc in tool_call.locations or []]
    raws += [item.path for item in tool_call.content or [] if getattr(item, "type", None) == "diff"]
    if isinstance(tool_call.raw_input, dict):
        data = cast("dict[str, object]", tool_call.raw_input)
        raws += [v for k in (*PATH_KEYS, *EXTRA_PATH_KEYS) if isinstance(v := data.get(k), str)]
        for key in PATH_LIST_KEYS:
            if isinstance(items := data.get(key), list):
                raws += [v for v in cast("list[object]", items) if isinstance(v, str)]
    return [_resolve(raw, cwd) for raw in raws]


class ToolCallTracker:
    """Everything the agent has said about each tool call in the current Turn."""

    def __init__(self) -> None:
        self._calls: dict[str, ToolCallUpdate] = {}

    def __len__(self) -> int:
        return len(self._calls)

    def observe(self, update: ToolCallStart | ToolCallProgress) -> None:
        self._calls[update.tool_call_id] = self.merged(_as_update(update))

    def merged(self, tool_call: ToolCallUpdate) -> ToolCallUpdate:
        """*tool_call* with earlier fields filled in; newer non-None fields win."""
        known = self._calls.get(tool_call.tool_call_id)
        if known is None:
            return tool_call
        newer = {
            f: getattr(tool_call, f) for f in MERGED_FIELDS if getattr(tool_call, f) is not None
        }
        return known.model_copy(update=newer)

    def clear(self) -> None:
        self._calls.clear()


def _as_update(update: ToolCallStart | ToolCallProgress) -> ToolCallUpdate:
    fields: dict[str, Any] = {f: getattr(update, f, None) for f in MERGED_FIELDS}
    return ToolCallUpdate(tool_call_id=update.tool_call_id, **fields)


class PriorApprovals:
    """Single-use, Turn-scoped approvals of exact effects."""

    def __init__(self) -> None:
        self._targets: list[Target] = []

    def __len__(self) -> int:
        return len(self._targets)

    def add(self, targets: Iterable[Target]) -> None:
        self._targets.extend(targets)

    def consume(self, target: Target) -> bool:
        """Use up one matching Prior Approval; False if there is none."""
        try:
            self._targets.remove(target)
        except ValueError:
            return False
        return True

    def clear(self) -> None:
        self._targets.clear()
