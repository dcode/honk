"""Dangerous Variables in a command's requested environment (#12, ADR-0001).

An approved command can be made to run something else entirely through its
environment: a dynamic-loader variable (``LD_PRELOAD``, ``DYLD_INSERT_LIBRARIES``)
injects code into every process, a shell-startup variable (``BASH_ENV``, ``ENV``)
runs a script first, an interpreter variable (``PYTHONSTARTUP``, ``NODE_OPTIONS``,
``PERL5OPT``) loads a module, a git variable (``GIT_SSH_COMMAND``, ``GIT_CONFIG_*``)
runs a program, and a changed ``PATH`` swaps which binary a name means.

When the agent asks for any of these, honk forces a one-off Allow once / Deny that
names them; ``auto_approve``, Standing Grants and Prior Approvals don't skip it, only
``--yolo`` does.

**The list is best-effort.** Programs read many variables and new ones appear; this
catches the well-known ways to turn an environment into code execution, not all of
them. The dialog always shows every requested variable, flagged or not.
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# Windows environment names are case-insensitive (``Path`` is ``PATH``).
CASE_INSENSITIVE = sys.platform == "win32"

# Exact names. Best-effort: see the module docstring.
DANGEROUS_NAMES = frozenset(
    {
        # dynamic loader (glibc / musl extras not covered by the LD_ prefix)
        "GCONV_PATH",
        # shells: startup files, prompt hooks, exported functions, option sets
        "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS",
        "SHELL", "IFS", "HOME", "XDG_CONFIG_HOME",
        # interpreters
        "NODE_OPTIONS", "NODE_PATH",
        "PERL5OPT", "PERL5LIB", "PERLLIB", "PERL5DB",
        "RUBYOPT", "RUBYLIB",
        "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
        "GOFLAGS", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTC",
        # git: programs it runs and where it reads config and hooks from
        "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS",
        "SSH_ASKPASS", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "GIT_PROXY_COMMAND",
        "GIT_TEMPLATE_DIR", "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE",
        # other programs that run a program named in a variable
        "EDITOR", "VISUAL", "PAGER", "MANPAGER", "LESSOPEN", "LESSCLOSE",
        # Windows command lookup and shell
        "PATHEXT", "COMSPEC", "PSMODULEPATH",
    }
)  # fmt: skip

# Name prefixes: whole families of loader, interpreter and tool settings.
DANGEROUS_PREFIXES = (
    "LD_",  # LD_PRELOAD, LD_LIBRARY_PATH, LD_AUDIT, ...
    "DYLD_",  # DYLD_INSERT_LIBRARIES, DYLD_LIBRARY_PATH, ...
    "PYTHON",  # PYTHONPATH, PYTHONSTARTUP, PYTHONHOME, ...
    "GIT_CONFIG",  # GIT_CONFIG, GIT_CONFIG_GLOBAL, GIT_CONFIG_COUNT, GIT_CONFIG_KEY_0, ...
    "BASH_FUNC_",  # exported bash functions override commands in bash scripts
    "NPM_CONFIG_",  # npm reads npm_config_* in any case (script-shell, node-options, ...)
    "CARGO_",  # CARGO_BUILD_RUSTC_WRAPPER, CARGO_TARGET_<triple>_RUNNER, ...
)
CASE_INSENSITIVE_PREFIXES = ("NPM_CONFIG_",)

# Flagged whenever the value differs from what honk itself inherited.
LOOKUP_NAMES = frozenset({"PATH"})

# Input keys where tool calls commonly put a command's environment.
ENV_KEYS = ("env", "environment", "envs", "env_vars")


def _fold(name: str) -> str:
    return name.upper() if CASE_INSENSITIVE else name


def is_lookup_name(name: str) -> bool:
    """``PATH``: dangerous when changed, not merely set."""
    return _fold(name) in LOOKUP_NAMES


def is_dangerous_name(name: str) -> bool:
    """Whether setting *name* at all can change what a command runs."""
    folded = _fold(name)
    if folded in DANGEROUS_NAMES or folded.startswith(DANGEROUS_PREFIXES):
        return True
    return name.upper().startswith(CASE_INSENSITIVE_PREFIXES)


def inherited_value(name: str, inherited: Mapping[str, str] | None = None) -> str | None:
    """*name*'s value in *inherited* (honk's own environment by default), if set."""
    inherited = os.environ if inherited is None else inherited
    if not CASE_INSENSITIVE:
        return inherited.get(name)
    return next((v for k, v in inherited.items() if k.upper() == name.upper()), None)


def dangerous_env(
    env: Iterable[tuple[str, str]], inherited: Mapping[str, str] | None = None
) -> list[str]:
    """Names in *env* that need a forced confirmation, in request order, without repeats.

    A name on the denylist is flagged whatever its value. ``PATH`` is flagged when it
    differs from *inherited* (honk's own environment by default).
    """
    base = os.environ if inherited is None else inherited
    flagged: list[str] = []
    for name, value in env:
        if name in flagged:
            continue
        if is_dangerous_name(name) or (
            is_lookup_name(name) and value != inherited_value(name, base)
        ):
            flagged.append(name)
    return flagged


def raw_env(raw_input: object) -> list[tuple[str, str]]:
    """Environment pairs a tool call's input asks for, read leniently.

    Accepts ``{"NAME": "value"}`` and ``[{"name": ..., "value": ...}]`` under any of
    :data:`ENV_KEYS`; non-string values are shown as text so nothing is dropped.
    """
    if not isinstance(raw_input, dict):
        return []
    data = cast("dict[object, object]", raw_input)
    pairs: list[tuple[str, str]] = []
    for key in ENV_KEYS:
        value = data.get(key)
        if isinstance(value, dict):
            items = cast("dict[object, object]", value).items()
            pairs += [(str(k), str(v)) for k, v in items]
        elif isinstance(value, list):
            for item in cast("list[object]", value):
                if isinstance(item, dict):
                    entry = cast("dict[object, object]", item)
                    if (name := entry.get("name")) is not None:
                        pairs.append((str(name), str(entry.get("value", ""))))
    return pairs


def warning_for(names: Iterable[str]) -> str:
    """The dialog's warning naming the flagged variables."""
    listed = ", ".join(names)
    return (
        f"⚠ Sets environment variables that can change what actually runs: {listed}. "
        "Allow once only if you expected them."
    )
