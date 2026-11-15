"""Read VS Code's persisted editor state — no extension required.

VS Code keeps per-workspace UI state in
``<user-data>/User/workspaceStorage/<hash>/state.vscdb`` (SQLite), with a
``workspace.json`` beside it naming the folder. The editor layout (open tabs,
MRU order, active group) is a JSON blob under ``memento/workbench.parts.editor``.

Caveats, surfaced to the user rather than hidden:

* VS Code flushes this state lazily (idle timer / window blur / shutdown), so it
  can lag behind the real UI by seconds to a minute.
* With Remote-SSH the state is stored on the *client* machine, not the remote.
* The blob format is internal and undocumented; parsing is defensive.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote, urlparse

from honk.ide.base import EditorSnapshot, OpenEditor

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

EDITOR_STATE_KEY = "memento/workbench.parts.editor"

# Product directory names, most common first.
PRODUCTS = ("Code", "Code - Insiders", "VSCodium", "Cursor", "Windsurf")


def user_data_roots(env: dict[str, str] | None = None) -> list[Path]:
    """Candidate ``<user-data>/User`` dirs for each VS Code flavour on this OS."""
    env = dict(os.environ) if env is None else env
    home = Path(env.get("HOME") or env.get("USERPROFILE") or Path.home())
    if sys.platform == "win32":
        base = Path(env.get("APPDATA") or home / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return [base / product / "User" for product in PRODUCTS]


def uri_to_path(uri: str) -> Path | None:
    parsed = urlparse(uri)
    if parsed.scheme not in ("file", ""):
        return None
    raw = unquote(parsed.path)
    # file:///c%3A/Users/... -> c:/Users/...
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    return Path(raw) if raw else None


def _workspace_folder(ws_dir: Path) -> Path | None:
    try:
        data = json.loads((ws_dir / "workspace.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    folder = cast("dict[str, Any]", data).get("folder")
    return uri_to_path(folder) if isinstance(folder, str) else None


def _norm(p: Path) -> str:
    s = str(p.resolve()) if p.exists() else str(p)
    return os.path.normcase(s)


def find_workspace_storage(cwd: Path, storage_dirs: Iterable[Path]) -> Path | None:
    """Find the storage dir whose folder is *cwd* or its nearest ancestor.

    When several match (same folder opened by multiple VS Code flavours), the
    most recently written ``state.vscdb`` wins.
    """
    target = _norm(cwd)
    best: tuple[int, float, Path] | None = None
    for storage in storage_dirs:
        if not storage.is_dir():
            continue
        for ws_dir in storage.iterdir():
            folder = _workspace_folder(ws_dir)
            db = ws_dir / "state.vscdb"
            if folder is None or not db.exists():
                continue
            f = _norm(folder)
            if target != f and not target.startswith(f.rstrip(os.sep) + os.sep):
                continue
            rank = (len(f), db.stat().st_mtime, ws_dir)
            if best is None or rank[:2] > best[:2]:
                best = rank
    return best[2] if best else None


def read_state_blob(db_path: Path) -> dict[str, Any] | None:
    # Open read-only so we never contend with VS Code's own writer.
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (EDITOR_STATE_KEY,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return cast("dict[str, Any]", value) if isinstance(value, dict) else None


def _leaves(node: Any) -> Iterator[dict[str, Any]]:
    if not isinstance(node, dict):
        return
    node = cast("dict[str, Any]", node)
    if node.get("type") == "leaf" and isinstance(node.get("data"), dict):
        yield cast("dict[str, Any]", node["data"])
    elif isinstance(children := node.get("data"), list):
        for child in cast("list[Any]", children):
            yield from _leaves(child)


def _editor_path(editor: Any) -> Path | None:
    if not isinstance(editor, dict):
        return None
    value = cast("dict[str, Any]", editor).get("value")
    if not isinstance(value, str):
        return None
    try:
        payload = json.loads(value)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    payload = cast("dict[str, Any]", payload)
    for key in ("resourceJSON", "resource", "modifiedInput"):
        res = payload.get(key)
        if isinstance(res, dict):
            res = cast("dict[str, Any]", res)
            if res.get("scheme", "file") != "file":
                return None
            raw = res.get("fsPath") or res.get("path")
            if isinstance(raw, str):
                return uri_to_path(raw) if raw.startswith("file:") else Path(raw)
            ext = res.get("external")
            if isinstance(ext, str):
                return uri_to_path(ext)
        elif isinstance(res, str):
            return uri_to_path(res)
    return None


def parse_editor_state(blob: dict[str, Any]) -> list[OpenEditor]:
    state = blob.get("editorpart.state", blob)
    if not isinstance(state, dict):
        return []
    state = cast("dict[str, Any]", state)
    grid = cast("dict[str, Any]", state.get("serializedGrid") or {})
    active_group = state.get("activeGroup")

    seen: dict[Path, OpenEditor] = {}
    for leaf in _leaves(grid.get("root")):
        editors = cast("list[Any]", leaf.get("editors") or [])
        mru = cast("list[int]", leaf.get("mru") or [])
        preview = leaf.get("preview")
        is_active_group = leaf.get("id") == active_group
        active_idx = mru[0] if mru else None
        # Present in MRU order so the most relevant file comes first.
        order = [i for i in mru if 0 <= i < len(editors)] + [
            i for i in range(len(editors)) if i not in mru
        ]
        for idx in order:
            path = _editor_path(editors[idx])
            if path is None or path in seen:
                continue
            seen[path] = OpenEditor(
                path=path,
                active=is_active_group and idx == active_idx,
                pinned=idx != preview,
            )
    # Exactly one active editor, ordered first.
    return sorted(seen.values(), key=lambda e: not e.active)


def snapshot(cwd: Path, storage_override: Path | None = None) -> EditorSnapshot | None:
    dirs = (
        [storage_override.expanduser()]
        if storage_override
        else [root / "workspaceStorage" for root in user_data_roots()]
    )
    ws = find_workspace_storage(cwd, dirs)
    if ws is None:
        return None
    db = ws / "state.vscdb"
    blob = read_state_blob(db)
    if blob is None:
        return EditorSnapshot(source="vscode", detail=f"no editor state in {db}")
    return EditorSnapshot(
        source="vscode",
        editors=parse_editor_state(blob),
        captured_at=datetime.fromtimestamp(db.stat().st_mtime, tz=UTC),
        detail=str(ws),
    )
