"""Protected Path hard blocks and Sensitive Path confirmations (#13).

Seams: ``HonkClient.write_text_file`` (fs/write_text_file) and
``HonkClient.request_permission`` (session/request_permission).
"""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING, Literal

import pytest
from acp import RequestError
from acp.schema import PermissionOption, ToolCallLocation, ToolCallUpdate

from honk.agent.client import HonkClient
from honk.agent.grants import grant_for
from honk.config import Config, FsConfig, PermissionsConfig, default_config_path

if TYPE_CHECKING:
    from pathlib import Path

    from tests.conftest import RecordingEvents

INVALID_PARAMS = -32602
AGENT_OPTS = [
    PermissionOption(option_id="yes", name="Allow", kind="allow_once"),
    PermissionOption(option_id="always", name="Always", kind="allow_always"),
    PermissionOption(option_id="no", name="Deny", kind="reject_once"),
]

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(workspace: Path) -> Path:
    git(workspace, "init", "-q")
    return workspace


def make_client(
    workspace: Path, events: RecordingEvents, *, outside: bool = False, **perm: object
) -> HonkClient:
    cfg = Config(
        permissions=PermissionsConfig(**perm),  # type: ignore[arg-type]
        fs=FsConfig(allow_outside_workspace=outside),
    )
    client = HonkClient(cfg, workspace, events)
    client.begin_turn()
    return client


def snapshot(path: Path) -> str | None:
    return path.read_text() if path.exists() else None


async def assert_protected(client: HonkClient, events: RecordingEvents, path: Path) -> None:
    before = snapshot(path)
    with pytest.raises(RequestError) as info:
        await client.write_text_file("s", str(path), "x")
    assert info.value.code == INVALID_PARAMS
    assert "protected" in str(info.value.data).lower()
    assert snapshot(path) == before
    assert events.permission_requests == []


# ------------------------------------------------------ fs/write_text_file: Protected
@needs_git
@pytest.mark.parametrize(
    "rel", [".git/hooks/pre-commit", ".git/config", ".git/info/exclude", ".gitmodules"]
)
async def test_write_to_protected_path_is_rejected_even_under_yolo(
    repo: Path, events: RecordingEvents, rel: str
) -> None:
    client = make_client(repo, events, yolo=True)
    await assert_protected(client, events, repo / rel)


@needs_git
async def test_protected_path_in_nested_checkout_is_rejected(
    repo: Path, events: RecordingEvents
) -> None:
    client = make_client(repo, events, yolo=True)
    await assert_protected(
        client, events, repo / "vendor" / "lib" / ".git" / "hooks" / "post-merge"
    )
    await assert_protected(client, events, repo / "vendor" / "lib" / ".gitmodules")


@needs_git
async def test_git_directory_name_is_matched_case_insensitively_on_macos_and_windows(
    repo: Path, events: RecordingEvents, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("honk.agent.paths.CASE_INSENSITIVE", True)
    client = make_client(repo, events, yolo=True)
    await assert_protected(client, events, repo / ".GIT" / "Hooks" / "pre-commit")
    await assert_protected(client, events, repo / ".GitModules")


@needs_git
async def test_symlink_into_protected_path_is_rejected(repo: Path, events: RecordingEvents) -> None:
    (repo / "innocent").symlink_to(repo / ".git" / "hooks")
    client = make_client(repo, events, yolo=True)
    with pytest.raises(RequestError) as info:
        await client.write_text_file("s", str(repo / "innocent" / "pre-commit"), "x")
    assert info.value.code == INVALID_PARAMS
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()


@needs_git
async def test_worktree_writes_to_the_shared_git_dir_are_rejected(
    repo: Path, events: RecordingEvents, tmp_path: Path
) -> None:
    git(
        repo,
        "-c",
        "user.email=t@e.x",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "i",
    )
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt))
    client = make_client(wt.resolve(), events, outside=True, yolo=True)
    await assert_protected(client, events, repo / ".git" / "hooks" / "pre-commit")
    await assert_protected(client, events, wt / ".git" / "hooks" / "pre-commit")


async def test_honk_config_file_is_protected(workspace: Path, events: RecordingEvents) -> None:
    client = make_client(workspace, events, outside=True, yolo=True)
    await assert_protected(client, events, default_config_path())


async def test_vscode_user_settings_are_protected(
    workspace: Path, events: RecordingEvents, tmp_path: Path
) -> None:
    client = make_client(workspace, events, outside=True, yolo=True)
    await assert_protected(client, events, tmp_path / "Code" / "User" / "settings.json")
    await assert_protected(client, events, tmp_path / "Code - Insiders" / "User" / "tasks.json")


async def test_an_ordinary_user_directory_is_not_protected(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events, yolo=True)
    await client.write_text_file("s", str(workspace / "User" / "notes.txt"), "ok")
    assert (workspace / "User" / "notes.txt").read_text() == "ok"


# ----------------------------------------------------- fs/write_text_file: Sensitive
SENSITIVE = [
    ".vscode/settings.json",
    ".idea/workspace.xml",
    ".venv/bin/activate",
    ".env",
    ".env.local",
    ".envrc",
    "pkg/.vscode/tasks.json",
]


@pytest.mark.parametrize("rel", SENSITIVE)
async def test_sensitive_write_prompts_with_allow_once_and_deny_only(
    workspace: Path, events: RecordingEvents, rel: str
) -> None:
    client = make_client(workspace, events, auto_approve=["edit"])
    events.permission_answer = "allow_once"
    await client.write_text_file("s", str(workspace / rel), "x")
    assert events.offered == [["allow_once", "reject_once"]]
    assert (workspace / rel).read_text() == "x"


async def test_denied_sensitive_write_does_not_happen(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events, auto_approve=["edit"])
    events.permission_answer = "reject_once"
    with pytest.raises(RequestError) as info:
        await client.write_text_file("s", str(workspace / ".env"), "SECRET=1")
    assert info.value.code == INVALID_PARAMS
    assert not (workspace / ".env").exists()


async def test_standing_grant_does_not_cover_a_sensitive_write(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events)
    grant = grant_for(
        ToolCallUpdate(
            tool_call_id="g",
            kind="edit",
            name="fs/write_text_file",
            locations=[ToolCallLocation(path=str(workspace / "a.txt"))],
        ),
        workspace,
    )
    assert grant is not None
    client.policy.grants.add(grant)
    events.permission_answer = "allow_once"
    await client.write_text_file("s", str(workspace / ".vscode" / "settings.json"), "x")
    assert len(events.permission_requests) == 1


async def test_sensitive_write_through_a_symlink_prompts(
    workspace: Path, events: RecordingEvents
) -> None:
    (workspace / ".idea").mkdir()
    (workspace / "link").symlink_to(workspace / ".idea")
    client = make_client(workspace, events, auto_approve=["edit"])
    events.permission_answer = "allow_once"
    await client.write_text_file("s", str(workspace / "link" / "x.xml"), "x")
    assert len(events.permission_requests) == 1


async def test_sensitive_write_under_yolo_is_not_prompted(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events, yolo=True)
    await client.write_text_file("s", str(workspace / ".env"), "A=1")
    assert events.permission_requests == []
    assert (workspace / ".env").read_text() == "A=1"


# --------------------------------------------- session/request_permission: Protected
def edit_call(
    path: Path, *, raw: bool = False, kind: Literal["edit", "delete", "move", "execute"] = "edit"
) -> ToolCallUpdate:
    if raw:
        return ToolCallUpdate(
            tool_call_id="c1",
            kind=kind,
            name="editor",
            raw_input={"path": str(path), "content": "x"},  # type: ignore[arg-type]
        )
    return ToolCallUpdate(
        tool_call_id="c1",
        kind=kind,
        name="editor",
        locations=[ToolCallLocation(path=str(path))],
    )


@needs_git
@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("kind", ["edit", "delete", "move"])
async def test_permission_request_for_protected_path_is_rejected_without_prompt(
    repo: Path, events: RecordingEvents, raw: bool, kind: Literal["edit", "delete", "move"]
) -> None:
    client = make_client(repo, events, yolo=True)
    resp = await client.request_permission(
        "s", edit_call(repo / ".git" / "hooks" / "pre-commit", raw=raw, kind=kind), AGENT_OPTS
    )
    assert getattr(resp.outcome, "option_id", None) == "no"
    assert events.permission_requests == []
    assert len(client.approvals) == 0


@needs_git
async def test_protected_request_without_reject_option_is_cancelled(
    repo: Path, events: RecordingEvents
) -> None:
    client = make_client(repo, events)
    resp = await client.request_permission("s", edit_call(repo / ".gitmodules"), [AGENT_OPTS[0]])
    assert resp.outcome.outcome == "cancelled"
    assert events.permission_requests == []


@needs_git
async def test_running_a_command_in_a_protected_directory_is_not_a_path_write(
    repo: Path, events: RecordingEvents
) -> None:
    client = make_client(repo, events, yolo=True)
    call = edit_call(repo / ".git" / "hooks", kind="execute")
    resp = await client.request_permission("s", call, AGENT_OPTS)
    assert getattr(resp.outcome, "option_id", None) == "yes"


# -------------------------------------------- session/request_permission: Sensitive
async def test_permission_request_for_sensitive_path_prompts_despite_auto_approve(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events, auto_approve=["edit"])
    events.permission_answer = "yes"
    call = edit_call(workspace / ".env", raw=True)
    resp = await client.request_permission("s", call, AGENT_OPTS)
    assert events.offered == [["yes", "no"]]
    assert getattr(resp.outcome, "option_id", None) == "yes"
    assert len(client.approvals) == 1


async def test_permission_request_for_sensitive_path_ignores_standing_grants(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events)
    plain = edit_call(workspace / "a.txt")
    grant = grant_for(plain, workspace)
    assert grant is not None
    client.policy.grants.add(grant)
    events.permission_answer = "no"
    resp = await client.request_permission("s", edit_call(workspace / ".vscode" / "x"), AGENT_OPTS)
    assert len(events.permission_requests) == 1
    assert getattr(resp.outcome, "option_id", None) == "no"


async def test_permission_request_for_sensitive_path_under_yolo_is_auto_approved(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events, yolo=True)
    resp = await client.request_permission("s", edit_call(workspace / ".envrc"), AGENT_OPTS)
    assert events.permission_requests == []
    assert getattr(resp.outcome, "option_id", None) == "yes"


async def test_permission_request_for_ordinary_path_still_auto_approves(
    workspace: Path, events: RecordingEvents
) -> None:
    client = make_client(workspace, events, auto_approve=["edit"])
    resp = await client.request_permission("s", edit_call(workspace / "a.txt"), AGENT_OPTS)
    assert events.permission_requests == []
    assert getattr(resp.outcome, "option_id", None) == "yes"


async def test_vscode_user_dir_is_matched_on_case_sensitive_platforms(
    workspace: Path, events: RecordingEvents, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("honk.agent.paths.CASE_INSENSITIVE", False)
    client = make_client(workspace, events, outside=True, yolo=True)
    await assert_protected(client, events, tmp_path / ".config" / "Code" / "User" / "settings.json")


async def test_honk_config_directory_is_protected(
    workspace: Path, events: RecordingEvents, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HONK_CONFIG", str(tmp_path / "honk" / "config.toml"))
    client = make_client(workspace, events, outside=True, yolo=True)
    await assert_protected(client, events, tmp_path / "honk" / "extra.toml")


async def test_a_config_file_in_a_shared_directory_does_not_protect_its_siblings(
    workspace: Path, events: RecordingEvents, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HONK_CONFIG", str(tmp_path / "shared" / "honk.toml"))
    client = make_client(workspace, events, outside=True, yolo=True)
    await client.write_text_file("s", str(tmp_path / "shared" / "other.txt"), "ok")
    await assert_protected(client, events, tmp_path / "shared" / "honk.toml")


# ------------------------------------------------------------- review follow-ups
async def test_sensitive_name_reached_through_a_symlink_prompts(
    workspace: Path, events: RecordingEvents
) -> None:
    (workspace / "notes.txt").write_text("n")
    (workspace / ".env").symlink_to(workspace / "notes.txt")
    client = make_client(workspace, events, auto_approve=["edit"])
    events.permission_answer = "allow_once"
    await client.write_text_file("s", str(workspace / ".env"), "SECRET=1")
    assert len(events.permission_requests) == 1


@needs_git
@pytest.mark.parametrize("kind", [None, "other"])
async def test_protected_path_is_rejected_for_calls_of_unspecified_kind(
    repo: Path, events: RecordingEvents, kind: str | None
) -> None:
    client = make_client(repo, events, yolo=True)
    call = ToolCallUpdate(
        tool_call_id="c",
        kind=kind,  # type: ignore[arg-type]
        locations=[ToolCallLocation(path=str(repo / ".git" / "hooks" / "pre-commit"))],
    )
    resp = await client.request_permission("s", call, AGENT_OPTS)
    assert getattr(resp.outcome, "option_id", None) == "no"


@needs_git
@pytest.mark.parametrize(
    "raw_input",
    [{"source": ".git/hooks/pre-commit", "destination": "x"}, {"paths": [".gitmodules"]}],
)
async def test_protected_path_named_as_a_move_source_or_in_a_list_is_rejected(
    repo: Path, events: RecordingEvents, raw_input: dict[str, object]
) -> None:
    client = make_client(repo, events, yolo=True)
    call = ToolCallUpdate(tool_call_id="c", kind="move", name="mv", raw_input=raw_input)
    resp = await client.request_permission("s", call, AGENT_OPTS)
    assert getattr(resp.outcome, "option_id", None) == "no"


@needs_git
async def test_submodule_git_dirs_inside_the_parent_repo_are_protected(
    repo: Path, events: RecordingEvents
) -> None:
    client = make_client(repo, events, yolo=True)
    await assert_protected(client, events, repo / ".git" / "modules" / "lib" / "hooks" / "x")
    await assert_protected(client, events, repo / ".git" / "worktrees" / "wt" / "config.worktree")


async def test_vscode_server_user_settings_are_protected(
    workspace: Path, events: RecordingEvents, tmp_path: Path
) -> None:
    client = make_client(workspace, events, outside=True, yolo=True)
    user = tmp_path / ".vscode-server" / "data" / "User"
    await assert_protected(client, events, user / "settings.json")
    await assert_protected(client, events, tmp_path / "Code - OSS" / "User" / "settings.json")


async def test_a_workspace_inside_a_sensitive_named_directory_is_not_all_sensitive(
    tmp_path: Path, events: RecordingEvents
) -> None:
    ws = tmp_path / ".venv" / "proj"
    ws.mkdir(parents=True)
    client = make_client(ws.resolve(), events, auto_approve=["edit"])
    await client.write_text_file("s", str(ws / "a.txt"), "ok")
    assert events.permission_requests == []
    events.permission_answer = "allow_once"
    await client.write_text_file("s", str(ws / ".env"), "x")
    assert len(events.permission_requests) == 1
