"""Protected and Sensitive Paths (#13, ADR-0001).

* **Protected Path**: never written through a Client RPC, whatever the user or
  ``--yolo`` says. Git hooks/config/info (including a worktree's or submodule's shared
  git common directory), ``.gitmodules``, honk's own configuration and VS Code's
  ``User/`` settings directories.
* **Sensitive Path**: written only after an explicit one-off confirmation (``--yolo``
  excepted): ``.vscode/``, ``.idea/``, ``.venv/``, ``.env*`` and ``.envrc``.

* **Credential path** (#14): never *embedded* from an ``@mention`` without asking:
  ``.ssh/``, ``.aws/``, ``.gnupg/``, ``.kube/``, ``.config/gcloud/``,
  ``.docker/config.json``, ``.netrc``, ``.npmrc``, ``.pypirc``, ``.git-credentials`` and
  ``*.pem``, ``*.key``, ``*.p12``, ``*.pfx``. Matched case-insensitively everywhere.

A path is classified both as given (absolute, ``..`` collapsed) and with symlinks
resolved, and the stricter result wins, so neither a symlink into a protected directory
nor one out of a sensitive directory slips through. Names are compared case-insensitively
on macOS and Windows.
"""

from __future__ import annotations

import enum
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from platformdirs import user_config_path

from honk.ide.git import common_dir

if TYPE_CHECKING:
    from collections.abc import Iterable

CASE_INSENSITIVE = sys.platform in ("darwin", "win32")

type Parts = tuple[str, ...]

GIT_PROTECTED = frozenset({"hooks", "config", "info"})
SENSITIVE_DIRS = frozenset({".vscode", ".idea", ".venv"})
# Editors whose per-user settings live in ``<name>/User``.
VSCODE_FAMILY = frozenset(
    {"code", "code - insiders", "code - oss", "vscodium", "cursor", "windsurf"}
)
# Remote/server installs keep them in ``<name>/data/User``.
VSCODE_SERVER = frozenset({".vscode-server", ".vscode-server-insiders"})
# Credential stores an @mention never embeds without asking (#14). Lower case.
CREDENTIAL_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube"})
CREDENTIAL_NAMES = frozenset({".netrc", ".npmrc", ".pypirc", ".git-credentials"})
CREDENTIAL_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
CREDENTIAL_DIR_SEQUENCES: tuple[Parts, ...] = ((".config", "gcloud"),)
"""Directories named by more than one component; everything below them matches."""
CREDENTIAL_FILE_SEQUENCES: tuple[Parts, ...] = ((".docker", "config.json"),)


class PathClass(enum.IntEnum):
    ORDINARY = 0
    SENSITIVE = 1
    PROTECTED = 2


def _fold(text: str) -> str:
    return text.casefold() if CASE_INSENSITIVE else text


def _parts(path: Path) -> Parts:
    return tuple(_fold(p) for p in path.parts)


def _absolute(path: Path) -> Path:
    """Absolute with ``..`` collapsed, symlinks left alone."""
    return Path(os.path.abspath(path))  # noqa: PTH100


def _canonical(path: Path) -> Path:
    return _absolute(path).resolve()


def _is_under(path: Parts, root: Parts) -> bool:
    return path[: len(root)] == root


@dataclass(frozen=True, slots=True)
class PathPolicy:
    """Classifies paths for one session."""

    workspace: Path
    """Sensitive names are matched below this directory, not in its ancestors."""
    git_dirs: tuple[Path, ...] = ()
    """Git common directories (``.git``, or a worktree's/submodule's real one)."""
    protected_files: tuple[Path, ...] = ()
    protected_dirs: tuple[Path, ...] = ()
    _protected_roots: tuple[Parts, ...] = field(init=False, repr=False, default=())
    _protected_file_parts: tuple[Parts, ...] = field(init=False, repr=False, default=())
    _workspace_parts: Parts = field(init=False, repr=False, default=())

    def __post_init__(self) -> None:
        roots = [_parts(_canonical(d) / sub) for d in self.git_dirs for sub in GIT_PROTECTED]
        roots += [_parts(_canonical(d)) for d in self.protected_dirs]
        object.__setattr__(self, "_protected_roots", tuple(roots))
        object.__setattr__(
            self,
            "_protected_file_parts",
            tuple(_parts(_canonical(f)) for f in self.protected_files),
        )
        object.__setattr__(self, "_workspace_parts", _parts(_canonical(self.workspace)))

    @classmethod
    def for_workspace(cls, workspace: Path, config_path: Path) -> PathPolicy:
        """Resolve the git common directory once and add honk's own config locations."""
        git_dirs = (found,) if (found := common_dir(workspace)) is not None else ()
        dirs = [user_config_path("honk", appauthor=False)]
        if config_path.parent.name.casefold() == "honk":
            dirs.append(config_path.parent)
        return cls(
            workspace,
            git_dirs=git_dirs,
            protected_files=(config_path,),
            protected_dirs=tuple(dirs),
        )

    def classify(self, path: Path) -> PathClass:
        """Stricter of the path as given and with symlinks resolved."""
        lexical = _absolute(path)
        return max(self._classify(lexical), self._classify(lexical.resolve()))

    def classify_all(self, paths: Iterable[Path]) -> PathClass:
        return max((self.classify(p) for p in paths), default=PathClass.ORDINARY)

    def _classify(self, path: Path) -> PathClass:
        parts = _parts(path)
        if self._is_protected(parts):
            return PathClass.PROTECTED
        if self._is_sensitive(parts):
            return PathClass.SENSITIVE
        return PathClass.ORDINARY

    def contains(self, path: Path) -> bool:
        """Inside the workspace both as given and with symlinks resolved."""
        lexical = _absolute(path)
        return all(
            _is_under(_parts(p), self._workspace_parts) for p in (lexical, lexical.resolve())
        )

    def is_credential(self, path: Path) -> bool:
        """A credential store (#14), as given or with symlinks resolved."""
        lexical = _absolute(path)
        return any(self._is_credential(_parts(p)) for p in (lexical, lexical.resolve()))

    def _below(self, parts: Parts) -> Parts:
        """Components below the workspace, or all of them for a path outside it.

        A project that happens to live under ``~/.venv`` or ``~/.aws`` isn't sensitive
        as a whole.
        """
        inside = _is_under(parts, self._workspace_parts)
        return parts[len(self._workspace_parts) :] if inside else parts

    def _is_credential(self, parts: Parts) -> bool:
        below = tuple(p.casefold() for p in self._below(parts))
        if not below:
            return False
        name = below[-1]
        if name in CREDENTIAL_NAMES or name.endswith(CREDENTIAL_SUFFIXES):
            return True
        if any(p in CREDENTIAL_DIRS for p in below):
            return True
        if any(below[-len(seq) :] == seq for seq in CREDENTIAL_FILE_SEQUENCES):
            return True
        return any(
            below[i : i + len(seq)] == seq
            for seq in CREDENTIAL_DIR_SEQUENCES
            for i in range(len(below))
        )

    def _is_sensitive(self, parts: Parts) -> bool:
        below = self._below(parts)
        return any(p in SENSITIVE_DIRS for p in below) or (
            bool(below) and below[-1].startswith(".env")
        )

    def _is_protected(self, parts: Parts) -> bool:
        if parts[-1] == _fold(".gitmodules") or parts in self._protected_file_parts:
            return True
        if any(_is_under(parts, root) for root in self._protected_roots):
            return True
        return _in_dot_git(parts) or _in_vscode_user_dir(parts)


def _in_dot_git(parts: Parts) -> bool:
    """``**/.git/{hooks,config,info}/**``, a submodule's or worktree's copies of them."""
    git, modules, worktrees = _fold(".git"), _fold("modules"), _fold("worktrees")
    for i in range(len(parts) - 1):
        if parts[i] != git:
            continue
        rest = parts[i + 1 :]
        if rest[0] in GIT_PROTECTED:
            return True
        if rest[0] == modules and any(p in GIT_PROTECTED for p in rest[1:]):
            return True
        if rest[0] == worktrees and rest[-1] == _fold("config.worktree"):
            return True
    return False


def _in_vscode_user_dir(parts: Parts) -> bool:
    user = _fold("User")
    for i in range(1, len(parts)):
        if parts[i] != user:
            continue
        before = parts[i - 1].casefold()
        if before in VSCODE_FAMILY or (
            before == "data" and i >= 2 and parts[i - 2].casefold() in VSCODE_SERVER
        ):
            return True
    return False
