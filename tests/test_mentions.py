"""Workspace-confined @mention embedding (#14, VULN-06).

Seams: ``parse_mentions`` (classification) and ``build_prompt`` (what is sent).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from acp.schema import PromptCapabilities

from honk.agent.paths import PathPolicy
from honk.agent.prompt import build_prompt, parse_mentions

EMBED = PromptCapabilities(embedded_context=True)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake home directory so ``@~/...`` never touches the real one."""
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True)
    (h / ".ssh" / "id_rsa").write_text("PRIVATE KEY\n")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    return h.resolve()


def reasons(text: str, cwd: Path) -> dict[str, str | None]:
    return {m.raw: m.reason for m in parse_mentions(text, cwd).mentions}


def test_ordinary_workspace_file_is_not_flagged(workspace: Path) -> None:
    (workspace / "src").mkdir()
    (workspace / "src" / "a.py").write_text("x = 1\n")
    assert reasons("@main.py @src/a.py @src", workspace) == {
        "main.py": None,
        "src/a.py": None,
        "src": None,
    }


def test_outside_workspace_is_flagged(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "notes.txt"
    outside.write_text("secret plans\n")
    got = reasons(f"@{outside} @../notes.txt", workspace)
    assert got == {str(outside): "outside the workspace"}  # same file, deduplicated


def test_home_credentials_are_flagged(workspace: Path, home: Path) -> None:
    (m,) = parse_mentions("paste @~/.ssh/id_rsa", workspace).mentions
    assert m.path == home / ".ssh" / "id_rsa"
    assert m.reason == "outside the workspace, credential path"


@pytest.mark.parametrize(
    "rel",
    [
        ".ssh/config",
        ".aws/credentials",
        ".gnupg/pubring.kbx",
        ".kube/config",
        ".config/gcloud/credentials.db",
        ".docker/config.json",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "certs/server.pem",
        "certs/server.KEY",
        "id.p12",
        "id.pfx",
    ],
)
def test_credential_patterns_inside_workspace(workspace: Path, rel: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n")
    assert reasons(f"@{rel}", workspace) == {rel: "credential path"}


@pytest.mark.parametrize(
    ("rel", "reason"),
    [
        (".env", "Sensitive Path"),
        (".env.local", "Sensitive Path"),
        (".envrc", "Sensitive Path"),
        (".vscode/settings.json", "Sensitive Path"),
        (".git/config", "Protected Path"),
    ],
)
def test_sensitive_and_protected_paths(workspace: Path, rel: str, reason: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n")
    assert reasons(f"@{rel}", workspace) == {rel: reason}


def test_ordinary_lookalikes_are_not_flagged(workspace: Path) -> None:
    for name in ("monkey.py", "keys.md", "environment.md", "aws.py"):
        (workspace / name).write_text("x\n")
    got = reasons("@monkey.py @keys.md @environment.md @aws.py", workspace)
    assert set(got.values()) == {None}


def test_symlink_out_of_workspace_is_flagged(workspace: Path, home: Path) -> None:
    link = workspace / "harmless.txt"
    try:
        link.symlink_to(home / ".ssh" / "id_rsa")
    except OSError:  # pragma: no cover - Windows without symlink privilege
        pytest.skip("symlinks not available")
    (m,) = parse_mentions("@harmless.txt", workspace).mentions
    assert m.path == home / ".ssh" / "id_rsa"
    assert m.reason == "outside the workspace, credential path"


def test_symlink_to_env_inside_workspace_is_flagged(workspace: Path) -> None:
    (workspace / ".env").write_text("TOKEN=1\n")
    try:
        (workspace / "config.txt").symlink_to(workspace / ".env")
    except OSError:  # pragma: no cover - Windows without symlink privilege
        pytest.skip("symlinks not available")
    assert reasons("@config.txt", workspace) == {"config.txt": "Sensitive Path"}


def test_workspace_named_like_a_credential_dir(tmp_path: Path) -> None:
    # Only names below the workspace count, not the workspace's own ancestors.
    ws = tmp_path / ".aws" / "project"
    ws.mkdir(parents=True)
    (ws / "main.py").write_text("x\n")
    assert reasons("@main.py", ws.resolve()) == {"main.py": None}


def test_explicit_policy_is_used(workspace: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    parts = parse_mentions("@main.py", workspace, PathPolicy(other))
    assert parts.mentions[0].reason == "outside the workspace"
    assert parts.flagged == parts.mentions


# --------------------------------------------------------------- build_prompt
def blocks_for(text: str, cwd: Path, **kw: object) -> list[str]:
    blocks, _ = build_prompt(text, cwd, EMBED, **kw)  # type: ignore[arg-type]
    return [b.type for b in blocks]


def test_flagged_mentions_are_links_unless_confirmed(workspace: Path) -> None:
    (workspace / ".env").write_text("TOKEN=1\n")
    assert blocks_for("@main.py @.env", workspace) == ["text", "resource", "resource_link"]
    assert blocks_for("@main.py @.env", workspace, embed_flagged=True) == [
        "text",
        "resource",
        "resource",
    ]


def test_link_only_never_reads_the_file(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = workspace / ".env"
    secret.write_text("TOKEN=1\n")
    real_read = Path.read_text

    def guarded(self: Path, *args: object, **kwargs: object) -> str:
        assert self != secret, "flagged file read without confirmation"
        return real_read(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", guarded)
    blocks, _ = build_prompt("@.env", workspace, EMBED)
    link = blocks[-1]
    assert link.type == "resource_link"
    assert link.uri == secret.as_uri()


def test_build_prompt_uses_given_parts(workspace: Path) -> None:
    parts = parse_mentions("@main.py", workspace)
    (workspace / "main.py").unlink()  # classified once; not re-parsed
    blocks, got = build_prompt("@main.py", workspace, EMBED, parts=parts)
    assert got is parts
    assert [b.type for b in blocks] == ["text", "resource_link"]


def test_workspace_itself_is_not_flagged(workspace: Path) -> None:
    assert reasons(f"@../{workspace.name}", workspace) == {f"../{workspace.name}": None}
