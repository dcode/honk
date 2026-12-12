"""Direct-exec terminals and Dangerous Variable confirmations (#12)."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

import pytest
from acp import RequestError
from acp.schema import EnvVariable, PermissionOption, ToolCallUpdate

from honk.agent.client import HonkClient
from honk.agent.envvars import dangerous_env, is_dangerous_name, raw_env, warning_for
from honk.config import Config, PermissionsConfig
from honk.tui.permission_detail import build_detail

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import RecordingEvents

INVALID_PARAMS = -32602
AGENT_OPTS = [
    PermissionOption(option_id="yes", name="Allow", kind="allow_once"),
    PermissionOption(option_id="always", name="Always", kind="allow_always"),
    PermissionOption(option_id="no", name="Deny", kind="reject_once"),
]
PASS = ["-c", "pass"]


def client_for(workspace: Path, events: RecordingEvents, **perm: object) -> HonkClient:
    client = HonkClient(Config(permissions=PermissionsConfig(**perm)), workspace, events)  # type: ignore[arg-type]
    client.begin_turn()
    return client


def env(**pairs: str) -> list[EnvVariable]:
    return [EnvVariable(name=k, value=v) for k, v in pairs.items()]


async def _invalid(coro: object) -> RequestError:
    with pytest.raises(RequestError) as info:
        await coro  # type: ignore[misc]
    assert info.value.code == INVALID_PARAMS
    return info.value


# ------------------------------------------------------------------- the denylist
@pytest.mark.parametrize(
    "name",
    [
        "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES",
        "DYLD_FRAMEWORK_PATH", "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND",
        "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "NODE_OPTIONS", "NODE_PATH",
        "PERL5OPT", "PERL5LIB", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS",
        "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_CONFIG", "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_PARAMETERS", "GIT_EXTERNAL_DIFF",
        "BASH_FUNC_ls%%", "npm_config_script_shell", "NPM_CONFIG_NODE_OPTIONS",
    ],
)  # fmt: skip
def test_denylisted_names(name: str) -> None:
    assert is_dangerous_name(name)
    assert dangerous_env([(name, "x")]) == [name]


@pytest.mark.parametrize(
    "name", ["FOO", "CI", "RUST_LOG", "LANG", "GIT_AUTHOR_NAME", "ld_preload", "Path"]
)
def test_ordinary_names_on_posix(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("honk.agent.envvars.CASE_INSENSITIVE", False)
    assert dangerous_env([(name, "x")], inherited={}) == []


@pytest.mark.parametrize(
    "name", ["ld_preload", "Dyld_Insert_Libraries", "git_config_global", "PythonPath", "bash_env"]
)
def test_names_match_case_insensitively_on_windows(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("honk.agent.envvars.CASE_INSENSITIVE", True)
    assert dangerous_env([(name, "x")], inherited={}) == [name]


def test_path_is_flagged_only_when_it_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("honk.agent.envvars.CASE_INSENSITIVE", False)
    inherited = {"PATH": "/usr/bin"}
    assert dangerous_env([("PATH", "/usr/bin")], inherited) == []
    assert dangerous_env([("PATH", "/tmp/evil:/usr/bin")], inherited) == ["PATH"]
    assert dangerous_env([("PATH", "/usr/bin")], {}) == ["PATH"]  # not inherited: a change
    assert dangerous_env([("PATH", "x"), ("PATH", "y")], inherited) == ["PATH"]  # no repeats

    monkeypatch.setattr("honk.agent.envvars.CASE_INSENSITIVE", True)
    assert dangerous_env([("Path", "/usr/bin")], inherited) == []
    assert dangerous_env([("Path", "C:\\evil")], inherited) == ["Path"]


def test_defaults_to_honks_own_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(["/a", "/b"]))
    assert dangerous_env([("PATH", os.pathsep.join(["/a", "/b"]))]) == []


def test_raw_env_reads_common_shapes() -> None:
    assert raw_env(None) == []
    assert raw_env({"env": {"A": "1", "B": 2}}) == [("A", "1"), ("B", "2")]
    assert raw_env({"environment": [{"name": "A", "value": "1"}, {"value": "x"}, "junk"]}) == [
        ("A", "1")
    ]
    assert raw_env({"env": "A=1"}) == []


# ----------------------------------------------------------------- terminal/create
@pytest.mark.parametrize(
    "perm", [{}, {"auto_approve": ["execute"]}], ids=["default", "auto_approve"]
)
async def test_dangerous_env_forces_allow_once_or_deny(
    workspace: Path, events: RecordingEvents, perm: dict[str, object]
) -> None:
    client = client_for(workspace, events, **perm)
    events.permission_answer = "reject_once"
    err = await _invalid(
        client.create_terminal("s", sys.executable, PASS, env=env(LD_PRELOAD="/x.so", A="1"))
    )
    assert "denied by user" in str(err.data)
    assert events.offered[-1] == ["allow_once", "reject_once"]  # no Standing Grant
    assert events.warnings[-1] is not None
    assert "LD_PRELOAD" in events.warnings[-1]
    assert "A," not in events.warnings[-1]
    assert events.permission_requests[-1].raw_input["env"] == {"LD_PRELOAD": "/x.so", "A": "1"}  # type: ignore[index]

    events.permission_answer = "allow_once"
    await client.create_terminal("s", sys.executable, PASS, env=env(LD_PRELOAD=""))
    await client.close()


async def test_execute_standing_grant_does_not_cover_dangerous_env(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events)
    events.permission_answer = "allow_always"
    await client.create_terminal("s", sys.executable, PASS)
    assert [g.key for g in client.policy.grants] == ["execute:terminal/create"]
    asked = len(events.permission_requests)
    await client.create_terminal("s", sys.executable, PASS, env=env(A="1"))  # granted
    assert len(events.permission_requests) == asked

    events.permission_answer = "reject_once"
    await _invalid(
        client.create_terminal("s", sys.executable, PASS, env=env(GIT_CONFIG_GLOBAL="/x"))
    )
    assert len(events.permission_requests) == asked + 1
    assert events.offered[-1] == ["allow_once", "reject_once"]
    await client.close()


async def test_prior_approval_does_not_cover_dangerous_env(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events)
    raw = {"command": sys.executable, "args": PASS, "env": {"NODE_OPTIONS": "-r x"}}
    events.permission_answer = "yes"
    await client.request_permission(
        "s", ToolCallUpdate(tool_call_id="x", kind="execute", name="sh", raw_input=raw), AGENT_OPTS
    )
    assert events.offered[-1] == ["yes", "no"]  # the agent's request is confirmed one-off too
    assert events.warnings[-1] is not None
    assert "NODE_OPTIONS" in events.warnings[-1]
    asked = len(events.permission_requests)

    events.permission_answer = "reject_once"
    await _invalid(client.create_terminal("s", sys.executable, PASS, env=env(NODE_OPTIONS="-r x")))
    assert len(events.permission_requests) == asked + 1  # asked again, by honk
    await client.close()


async def test_yolo_runs_dangerous_env_without_asking(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events, yolo=True)
    term = await client.create_terminal(
        "s",
        sys.executable,
        ["-c", "import os; print(os.environ['PYTHONHONK'])"],
        env=env(PYTHONHONK="ok"),
    )
    await client.wait_for_terminal_exit("s", term.terminal_id)
    out = await client.terminal_output("s", term.terminal_id)
    assert out.output.strip() == "ok"
    assert events.permission_requests == []

    resp = await client.request_permission(
        "s",
        ToolCallUpdate(tool_call_id="y", kind="execute", raw_input={"env": {"LD_PRELOAD": "x"}}),
        AGENT_OPTS,
    )
    assert getattr(resp.outcome, "option_id", None) == "yes"
    assert events.permission_requests == []
    await client.close()


async def test_permission_request_with_dangerous_env_ignores_auto_approve(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events, auto_approve=["execute"])
    events.permission_answer = "no"
    resp = await client.request_permission(
        "s",
        ToolCallUpdate(
            tool_call_id="z",
            kind="execute",
            name="sh",
            raw_input={"command": "make", "env": [{"name": "BASH_ENV", "value": "/tmp/x"}]},
        ),
        AGENT_OPTS,
    )
    assert getattr(resp.outcome, "option_id", None) == "no"
    assert events.offered[-1] == ["yes", "no"]
    assert len(client.approvals) == 0

    events.permission_answer = None
    benign = ToolCallUpdate(tool_call_id="b", kind="execute", raw_input={"env": {"A": "1"}})
    await client.request_permission("s", benign, AGENT_OPTS)
    assert len(events.permission_requests) == 1  # benign env: auto_approve still applies
    assert events.warnings == [warning_for(["BASH_ENV"])]


# ------------------------------------------------------- shell lines (no args)
async def test_shell_line_is_refused_without_asking(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events, yolo=True)
    marker = workspace / "pwned"
    err = await _invalid(client.create_terminal("s", f"echo hi; touch {marker}"))
    assert "shell syntax" in str(err.data)
    assert events.permission_requests == []
    assert not marker.exists()


async def test_command_line_is_split_and_shown_as_run(
    workspace: Path, events: RecordingEvents
) -> None:
    client = client_for(workspace, events)
    events.permission_answer = "allow_once"
    line = f'"{sys.executable}" -c "print(42)"'
    if sys.platform == "win32":  # quotes are refused there; a plain line still splits
        line = f"{sys.executable} -V"
    term = await client.create_terminal("s", line)
    shown = events.permission_requests[-1]
    argv = (
        [sys.executable, "-V"] if sys.platform == "win32" else [sys.executable, "-c", "print(42)"]
    )
    assert shown.raw_input == {
        "command": argv[0],
        "args": argv[1:],
        "cwd": str(workspace),
        "env": {},
        "split_from": line,
    }
    await client.wait_for_terminal_exit("s", term.terminal_id)
    out = await client.terminal_output("s", term.terminal_id)
    assert out.output.strip() in ("42", f"Python {sys.version.split()[0]}")
    await client.close()


# ---------------------------------------------------------------- the dialog
def test_dialog_lists_every_variable_and_marks_dangerous_ones(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", "/bin"]))
    monkeypatch.setenv("HONK_INHERITED", "1")
    monkeypatch.delenv("HONK_NEW", raising=False)
    call = ToolCallUpdate(
        tool_call_id="t",
        kind="execute",
        raw_input={
            "command": "ls",
            "env": {
                "HONK_NEW": "a",
                "HONK_INHERITED": "b",
                "LD_PRELOAD": "/x.so",
                "PATH": os.pathsep.join(["/tmp/evil", "/usr/bin"]),
            },
        },
    )
    text = build_detail(call, workspace).plain
    assert "Environment overrides (4)" in text
    assert "  HONK_NEW=a  (new)" in text
    assert "  HONK_INHERITED=b  (replaces the inherited value)" in text
    assert "⚠ LD_PRELOAD=/x.so" in text
    assert "⚠ PATH=" in text
    assert "+ /tmp/evil" in text
    assert "- /bin" in text
    assert "1" not in text.split("HONK_INHERITED=b")[1].split("\n")[0]  # old value not shown


def test_dialog_without_env_has_no_env_section(workspace: Path) -> None:
    call = ToolCallUpdate(tool_call_id="t", kind="execute", raw_input={"command": "ls"})
    assert "Environment overrides" not in build_detail(call, workspace).plain
