"""Turn user input plus workspace context into ACP prompt content blocks.

``@mentions`` are confined to the workspace (#14, VULN-06): a mention is embedded
automatically only if it resolves, symlinks included, to a non-sensitive path inside
the workspace. Anything else is *flagged* with a reason; the UI asks before embedding
it and otherwise sends a ``resource_link`` without reading the file.
"""

from __future__ import annotations

import mimetypes
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from acp.schema import (
    EmbeddedResourceContentBlock,
    PromptCapabilities,
    ResourceContentBlock,
    TextContentBlock,
    TextResourceContents,
)

from honk.agent.framing import escape_framed
from honk.agent.paths import PathClass, PathPolicy

if TYPE_CHECKING:
    from honk.ide.base import EditorSnapshot

type PromptBlock = TextContentBlock | ResourceContentBlock | EmbeddedResourceContentBlock

EMBED_MAX_BYTES = 256 * 1024
MAX_CONTEXT_FILES = 10
LINK_ONLY = PromptCapabilities(embedded_context=False)

OUTSIDE_WORKSPACE = "outside the workspace"
CREDENTIAL_PATH = "credential path"
PATH_CLASS_REASON = {PathClass.SENSITIVE: "Sensitive Path", PathClass.PROTECTED: "Protected Path"}

# @path, @./path, @"path with spaces". Must start a word so emails don't match.
_MENTION = re.compile(r"""(?<![\w@])@(?:"(?P<quoted>[^"]+)"|(?P<bare>[^\s"'`,;()]+))""")


@dataclass(frozen=True, slots=True)
class Mention:
    raw: str
    path: Path
    """Resolved (symlinks followed): what would actually be read."""
    reason: str | None = None
    """Why this needs confirmation before embedding; ``None`` embeds automatically."""

    @property
    def flagged(self) -> bool:
        return self.reason is not None


@dataclass(slots=True)
class PromptParts:
    text: str
    mentions: list[Mention] = field(default_factory=list[Mention])
    unresolved: list[str] = field(default_factory=list[str])

    @property
    def flagged(self) -> list[Mention]:
        return [m for m in self.mentions if m.flagged]


def attachment_reason(path: Path, policy: PathPolicy) -> str | None:
    """Why *path* may not be embedded without asking, or ``None`` if it may (#14)."""
    reasons: list[str] = []
    if not policy.contains(path):
        reasons.append(OUTSIDE_WORKSPACE)
    if policy.is_credential(path):
        reasons.append(CREDENTIAL_PATH)
    elif (cls := policy.classify(path)) is not PathClass.ORDINARY:
        reasons.append(PATH_CLASS_REASON[cls])
    return ", ".join(reasons) or None


def parse_mentions(text: str, cwd: Path, policy: PathPolicy | None = None) -> PromptParts:
    """Find ``@mentions`` and classify each existing one against *policy*'s workspace."""
    policy = policy or PathPolicy(cwd)
    parts = PromptParts(text=text)
    seen: set[Path] = set()
    for m in _MENTION.finditer(text):
        raw = m.group("quoted") or m.group("bare") or ""
        raw = raw.rstrip(".:!?")  # trailing sentence punctuation
        candidate = Path(raw).expanduser()
        path = candidate if candidate.is_absolute() else cwd / candidate
        if path.exists():
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                reason = attachment_reason(path, policy)
                parts.mentions.append(Mention(raw=raw, path=resolved, reason=reason))
        else:
            parts.unresolved.append(raw)
    return parts


def _display(path: Path, cwd: Path) -> str:
    try:
        return str(path.relative_to(cwd))
    except ValueError:
        return str(path)


def resource_for(
    path: Path, caps: PromptCapabilities, *, description: str | None = None
) -> PromptBlock:
    uri = path.as_uri()
    mime, _ = mimetypes.guess_type(path.name)
    is_file = path.is_file()
    size = path.stat().st_size if is_file else None
    if caps.embedded_context and is_file and size is not None and size <= EMBED_MAX_BYTES:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            pass
        else:
            return EmbeddedResourceContentBlock(
                type="resource",
                resource=TextResourceContents(uri=uri, text=text, mime_type=mime or "text/plain"),
            )
    return ResourceContentBlock(
        type="resource_link",
        uri=uri,
        name=path.name,
        mime_type=mime if is_file else None,
        size=size,
        description=description,
    )


def editor_context_text(snap: EditorSnapshot, cwd: Path) -> str | None:
    """The ``<editor-context>`` block, or ``None`` if there is nothing to say.

    Every interpolated value (paths, the source) goes through :func:`escape_framed`
    (#9, VULN-09), so a crafted filename can't close the block or add a line to it.
    """

    def shown(paths: list[Path]) -> str:
        return ", ".join(escape_framed(_display(p, cwd)) for p in paths)

    lines: list[str] = []
    if (active := snap.active) is not None:
        lines.append(f"Active file in the user's editor: {shown([active])}")
    others = [p for p in snap.open_paths if p != active][:MAX_CONTEXT_FILES]
    if others:
        lines.append(f"Other open editor tabs: {shown(others)}")
    if snap.modified:
        lines.append(f"Files with uncommitted changes: {shown(snap.modified[:MAX_CONTEXT_FILES])}")
    if not lines:
        return None
    body = "\n".join(lines)
    return f'<editor-context source="{escape_framed(snap.source)}">\n{body}\n</editor-context>'


def build_prompt(
    text: str,
    cwd: Path,
    caps: PromptCapabilities,
    *,
    snapshot: EditorSnapshot | None = None,
    attach_active: bool = True,
    parts: PromptParts | None = None,
    policy: PathPolicy | None = None,
    embed_flagged: bool = False,
) -> tuple[list[PromptBlock], PromptParts]:
    """Blocks for one prompt.

    *parts* are the mentions the user was shown (parsed now if omitted). Flagged ones
    are embedded only with *embed_flagged* (the user chose Embed, or ``--yolo``);
    otherwise they go as a ``resource_link`` and the file isn't read.
    """
    if parts is None:
        parts = parse_mentions(text, cwd, policy)
    blocks: list[PromptBlock] = []
    if snapshot is not None and (ctx := editor_context_text(snapshot, cwd)):
        blocks.append(TextContentBlock(type="text", text=ctx))
    blocks.append(TextContentBlock(type="text", text=text))

    mentioned = {m.path for m in parts.mentions}
    blocks.extend(
        resource_for(m.path, caps if embed_flagged or not m.flagged else LINK_ONLY)
        for m in parts.mentions
    )
    if (
        attach_active
        and snapshot is not None
        and (active := snapshot.active) is not None
        and active not in mentioned
        and active.is_file()
    ):
        # Always a link (never embedded): the agent can read it if it cares.
        blocks.append(resource_for(active, LINK_ONLY, description="active editor file"))
    return blocks, parts
