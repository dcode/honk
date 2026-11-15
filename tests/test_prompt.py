from __future__ import annotations

from pathlib import Path

from acp.schema import PromptCapabilities

from honk.agent.prompt import (
    EMBED_MAX_BYTES,
    build_prompt,
    editor_context_text,
    parse_mentions,
    resource_for,
)
from honk.ide.base import EditorSnapshot, OpenEditor

EMBED = PromptCapabilities(embedded_context=True)
LINK = PromptCapabilities()


def test_parse_mentions(workspace: Path) -> None:
    (workspace / "dir with space").mkdir()
    parts = parse_mentions(
        'look at @main.py, @"dir with space" and @missing.txt; mail me@example.com @main.py.',
        workspace,
    )
    assert [m.raw for m in parts.mentions] == ["main.py", "dir with space"]
    assert parts.unresolved == ["missing.txt"]


def test_absolute_mention(workspace: Path) -> None:
    parts = parse_mentions(f"@{workspace / 'main.py'}", Path("/"))
    assert parts.mentions[0].path == workspace / "main.py"


def test_resource_embedded_vs_link(workspace: Path) -> None:
    f = workspace / "main.py"
    emb = resource_for(f, EMBED)
    assert emb.type == "resource"
    link = resource_for(f, LINK)
    assert link.type == "resource_link"
    assert link.uri == f.as_uri()

    big = workspace / "big.txt"
    big.write_text("x" * (EMBED_MAX_BYTES + 1))
    assert resource_for(big, EMBED).type == "resource_link"

    binary = workspace / "b.bin"
    binary.write_bytes(b"\xff\xfe\x00\x80")
    assert resource_for(binary, EMBED).type == "resource_link"

    d = resource_for(workspace, EMBED)
    assert d.type == "resource_link"
    assert d.size is None


def test_editor_context_text(workspace: Path) -> None:
    snap = EditorSnapshot(
        source="vscode",
        editors=[OpenEditor(workspace / "main.py", active=True), OpenEditor(workspace / "b.py")],
        modified=[workspace / "main.py", Path("/elsewhere/x.py")],
    )
    txt = editor_context_text(snap, workspace)
    assert txt is not None
    assert "Active file in the user's editor: main.py" in txt
    assert "Other open editor tabs: b.py" in txt
    assert str(Path("/elsewhere/x.py")) in txt
    assert editor_context_text(EditorSnapshot(source="none"), workspace) is None


def test_build_prompt_attaches_active(workspace: Path) -> None:
    snap = EditorSnapshot(source="vscode", editors=[OpenEditor(workspace / "main.py", active=True)])
    blocks, _ = build_prompt("hello", workspace, EMBED, snapshot=snap)
    types = [b.type for b in blocks]
    assert types == ["text", "text", "resource_link"]
    assert blocks[-1].description == "active editor file"  # type: ignore[union-attr]

    blocks, parts = build_prompt("see @main.py", workspace, EMBED, snapshot=snap)
    assert [b.type for b in blocks] == ["text", "text", "resource"]
    assert len(parts.mentions) == 1

    blocks, _ = build_prompt("hello", workspace, EMBED, snapshot=snap, attach_active=False)
    assert [b.type for b in blocks] == ["text", "text"]

    blocks, _ = build_prompt("hello", workspace, EMBED)
    assert [b.type for b in blocks] == ["text"]
