"""Standing Grants (#10): keying, directory scoping, Turn expiry, revocation."""

from __future__ import annotations

from pathlib import Path

from acp.schema import ToolCallLocation, ToolCallUpdate

from honk.agent.grants import GrantStore, StandingGrant, grant_for

CWD = Path("/w").resolve()  # resolved: on Windows this gains a drive letter


def w(rel: str) -> str:
    return str(CWD / rel)


def tc(
    kind: str = "edit", name: str | None = "editor", paths: list[str] | None = None
) -> ToolCallUpdate:
    locs = [ToolCallLocation(path=p) for p in (paths or [])]
    return ToolCallUpdate(tool_call_id="1", kind=kind, name=name, locations=locs)  # type: ignore[arg-type]


def test_no_grant_without_name() -> None:
    assert grant_for(tc(name=None, paths=[w("a.py")]), CWD) is None
    assert grant_for(tc("execute", name=""), CWD) is None


def test_file_grant_needs_locations_and_scopes_to_their_dirs() -> None:
    assert grant_for(tc(paths=[]), CWD) is None
    g = grant_for(tc(paths=["src/a.py", w("docs/b.md")]), CWD)
    assert g is not None
    assert g == StandingGrant("edit", "editor", ((CWD / "docs"), (CWD / "src")))
    assert g.scope == f"in {CWD / 'docs'}, {CWD / 'src'}"
    assert g.matches(tc(paths=[w("src/deep/c.py")]), CWD)
    assert g.matches(tc(paths=[w("src/a.py"), "docs/x.md"]), CWD)
    # Any location outside the granted subtrees, or none at all, doesn't match.
    assert not g.matches(tc(paths=[w("src/a.py"), w("other.py")]), CWD)
    assert not g.matches(tc(paths=[w("srcfoo/a.py")]), CWD)  # prefix, not a subdirectory
    assert not g.matches(tc(paths=[w("src/../secret.py")]), CWD)  # resolved before matching
    assert not g.matches(tc(paths=[]), CWD)
    # Same scope but a different tool or kind doesn't match.
    assert not g.matches(tc(name="other", paths=[w("src/a.py")]), CWD)
    assert not g.matches(tc("delete", paths=[w("src/a.py")]), CWD)


def test_execute_and_other_kinds() -> None:
    shell = grant_for(tc("execute", "shell"), CWD)
    assert shell is not None
    assert shell.turn_scoped
    assert shell.scope == "until this Turn ends"
    assert shell.matches(tc("execute", "shell", ["/anywhere"]), CWD)  # not path-scoped
    web = grant_for(tc("fetch", "web"), CWD)
    assert web is not None
    assert not web.turn_scoped
    assert web.scope == "this session"
    assert web.key == "fetch:web"
    assert grant_for(tc(None, "x"), CWD) == StandingGrant("other", "x")  # type: ignore[arg-type]


def test_store_add_widens_find_end_turn_and_revoke() -> None:
    store = GrantStore()
    a = grant_for(tc(paths=[w("src/a.py")]), CWD)
    b = grant_for(tc(paths=[w("docs/b.md")]), CWD)
    shell = grant_for(tc("execute", "shell"), CWD)
    web = grant_for(tc("fetch", "web"), CWD)
    for g in (a, b, shell, web):
        assert g is not None
        store.add(g)
    assert len(store) == 3  # a and b merged into one edit:editor grant
    (edit, *_) = list(store)
    assert edit.dirs == ((CWD / "docs"), (CWD / "src"))
    assert store.find(tc(paths=[w("docs/x")]), CWD) == edit
    assert store.find(tc(paths=["/tmp/x"]), CWD) is None

    assert [g.key for g in store.end_turn()] == ["execute:shell"]
    assert [g.key for g in store] == ["edit:editor", "fetch:web"]

    assert store.revoke("9") == []
    assert store.revoke("nope") == []
    assert [g.key for g in store.revoke("web")] == ["fetch:web"]
    assert [g.key for g in store.revoke("1")] == ["edit:editor"]
    store.add(StandingGrant("fetch", "web"))
    assert [g.key for g in store.revoke("fetch:web")] == ["fetch:web"]
    store.add(StandingGrant("fetch", "web"))
    assert len(store.revoke("all")) == 1
    assert len(store) == 0
