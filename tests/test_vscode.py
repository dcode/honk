from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from honk.ide import vscode
from honk.ide.vscode import (
    EDITOR_STATE_KEY,
    find_workspace_storage,
    parse_editor_state,
    snapshot,
    uri_to_path,
    user_data_roots,
)


def _editor(path: Path) -> dict[str, Any]:
    value = {"resourceJSON": {"$mid": 1, "fsPath": str(path), "path": str(path), "scheme": "file"}}
    return {"id": "workbench.editors.files.fileEditorInput", "value": json.dumps(value)}


def editor_blob(
    groups: list[tuple[int, list[Path], list[int]]], active_group: int
) -> dict[str, Any]:
    leaves = [
        {
            "type": "leaf",
            "data": {"id": gid, "editors": [_editor(p) for p in paths], "mru": mru, "preview": -1},
        }
        for gid, paths, mru in groups
    ]
    return {
        "editorpart.state": {
            "serializedGrid": {"root": {"type": "branch", "data": leaves}},
            "activeGroup": active_group,
        }
    }


def make_storage(root: Path, folder: Path, blob: dict[str, Any] | None, name: str = "abc") -> Path:
    ws = root / name
    ws.mkdir(parents=True)
    (ws / "workspace.json").write_text(json.dumps({"folder": folder.as_uri()}))
    db = sqlite3.connect(ws / "state.vscdb")
    db.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    if blob is not None:
        db.execute("INSERT INTO ItemTable VALUES (?, ?)", (EDITOR_STATE_KEY, json.dumps(blob)))
    db.commit()
    db.close()
    return ws


def test_uri_to_path() -> None:
    assert uri_to_path("file:///home/me/a%20b.py") == Path("/home/me/a b.py")
    assert uri_to_path("file:///c%3A/Users/x.py") == Path("c:/Users/x.py")
    assert uri_to_path("vscode-remote://ssh-remote+box/x") is None
    assert uri_to_path("file://") is None


def test_parse_editor_state_active_and_order(tmp_path: Path) -> None:
    a, b, c = (tmp_path / n for n in ("a.py", "b.py", "c.py"))
    blob = editor_blob([(1, [a, b], [1, 0]), (2, [c], [0])], active_group=1)
    eds = parse_editor_state(blob)
    assert [e.path for e in eds] == [b, a, c]
    assert [e.active for e in eds] == [True, False, False]


def test_parse_editor_state_tolerates_junk() -> None:
    assert parse_editor_state({"editorpart.state": "nope"}) == []
    blob: dict[str, Any] = {
        "serializedGrid": {
            "root": {
                "type": "branch",
                "data": [
                    "junk",
                    {
                        "type": "leaf",
                        "data": {
                            "id": 0,
                            "editors": [
                                {"value": "not json"},
                                {"value": json.dumps({"resourceJSON": {"scheme": "untitled"}})},
                                {"value": json.dumps({"resource": "file:///x/y.txt"})},
                                {"value": json.dumps([1])},
                                {"value": 3},
                                "str",
                            ],
                        },
                    },
                ],
            }
        },
        "activeGroup": 0,
    }
    eds = parse_editor_state(blob)
    assert [e.path for e in eds] == [Path("/x/y.txt")]


def test_find_workspace_prefers_nearest_ancestor(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    sub = project / "pkg"
    sub.mkdir(parents=True)
    storage = tmp_path / "storage"
    outer = make_storage(storage, tmp_path, {}, name="outer")
    inner = make_storage(storage, project, {}, name="inner")
    (storage / "nojson").mkdir()
    assert find_workspace_storage(sub, [storage, tmp_path / "missing"]) == inner
    assert find_workspace_storage(tmp_path / "elsewhere", [storage]) == outer


def test_find_workspace_none(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    make_storage(storage, tmp_path / "other", {})
    assert find_workspace_storage(tmp_path / "proj", [storage]) is None


def test_snapshot_end_to_end(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    f = project / "main.py"
    storage = tmp_path / "storage"
    make_storage(storage, project, editor_blob([(0, [f], [0])], active_group=0))
    snap = snapshot(project, storage)
    assert snap is not None
    assert snap.source == "vscode"
    assert snap.active == f
    assert snap.captured_at is not None


def test_snapshot_without_editor_key(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    storage = tmp_path / "storage"
    make_storage(storage, project, None)
    snap = snapshot(project, storage)
    assert snap is not None
    assert snap.editors == []
    assert "no editor state" in (snap.detail or "")


def test_snapshot_no_match(tmp_path: Path) -> None:
    assert snapshot(tmp_path, tmp_path / "nothing") is None


def test_read_state_blob_bad_db(tmp_path: Path) -> None:
    bad = tmp_path / "state.vscdb"
    bad.write_text("not sqlite")
    assert vscode.read_state_blob(bad) is None


def test_read_state_blob_non_dict(tmp_path: Path) -> None:
    db_path = tmp_path / "state.vscdb"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE ItemTable (key TEXT, value BLOB)")
    db.execute("INSERT INTO ItemTable VALUES (?, ?)", (EDITOR_STATE_KEY, "[1,2]"))
    db.commit()
    db.close()
    assert vscode.read_state_blob(db_path) is None


@pytest.mark.parametrize(
    ("platform", "expected_part"),
    [("linux", ".config"), ("darwin", "Application Support"), ("win32", "Roaming")],
)
def test_user_data_roots(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected_part: str
) -> None:
    monkeypatch.setattr("sys.platform", platform)
    roots = user_data_roots({"HOME": "/h", "USERPROFILE": "/h"})
    assert all(expected_part in str(r) for r in roots)
    assert roots[0].name == "User"
    assert roots[0].parent.name == "Code"


def test_workspace_json_not_dict(tmp_path: Path) -> None:
    ws = tmp_path / "s" / "x"
    ws.mkdir(parents=True)
    (ws / "workspace.json").write_text("[]")
    (ws / "state.vscdb").write_text("")
    assert find_workspace_storage(tmp_path, [tmp_path / "s"]) is None
    assert ws.exists()
