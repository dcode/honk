"""Copy on select, and large pastes shown as placeholders."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from acp.schema import FileEditToolCallContent, ToolCallProgress, ToolCallStart
from textual import events
from textual.widgets import Static

from honk.tui.app import HonkApp
from honk.tui.pastes import PasteStore
from honk.tui.screens import AttachmentScreen
from honk.tui.widgets import AgentMessage, PromptInput, ToolCallWidget, UserMessage
from tests.test_app import make_app, notices, wait_for

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widget import Widget

    from honk.config import Config

BIG = "one\ntwo\nthree\n"
TAG = "[Pasted Text #1, 3 Lines]"


@pytest.fixture
def copied(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Everything put on the clipboard, in order."""
    out: list[str] = []

    def fake(_self: HonkApp, text: str) -> None:
        out.append(text)

    monkeypatch.setattr(HonkApp, "copy_to_clipboard", fake)
    return out


async def ready(pilot: Pilot[None], app: HonkApp) -> PromptInput:
    await wait_for(pilot, lambda: app.ready)
    prompt = app.query_one(PromptInput)
    prompt.focus()
    await pilot.pause()
    return prompt


async def paste(pilot: Pilot[None], text: str) -> None:
    pilot.app.post_message(events.Paste(text))
    await pilot.pause()


async def drag(
    pilot: Pilot[None], widget: Widget, start: tuple[int, int], end: tuple[int, int]
) -> None:
    await pilot.mouse_down(widget, offset=start)
    await pilot.hover(widget, offset=end)
    await pilot.mouse_up(widget, offset=end)
    await pilot.pause()


# ------------------------------------------------------------------ PasteStore
def test_small_pastes_stay_inline() -> None:
    store = PasteStore()
    assert store.collapse("a\r\nb") == "a\nb"
    assert store.collapse("x" * 800) == "x" * 800


def test_placeholders_number_count_and_expand() -> None:
    store = PasteStore()
    assert store.collapse("one\rtwo\rthree\r") == TAG
    assert store.collapse("x" * 801) == "[Pasted Text #2, 1 Line]"
    assert store.collapse(f"a\nb\n{TAG}") == "[Pasted Text #3, 3 Lines]"
    assert store.expand(f"see {TAG}!") == f"see {BIG}!"
    assert store.expand("[Pasted Text #3, 3 Lines]") == f"a\nb\n{TAG}"  # not recursive
    unknown = "[Pasted Text #9, 3 Lines]"
    assert store.expand(unknown) == unknown
    assert store.spans(f"{unknown} {TAG}") == [(26, 26 + len(TAG))]


# ------------------------------------------------------------------ paste
async def test_paste_is_collapsed_and_sent_in_full(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await pilot.press(*"echo ")
        await paste(pilot, BIG + "@main.py")
        tag = "[Pasted Text #1, 4 Lines]"
        assert prompt.text == f"echo {tag}"
        assert [m.raw for m in app.mention_preview] == ["main.py"]
        await pilot.press("enter")
        await wait_for(pilot, lambda: not app.busy and bool(app.query(AgentMessage)))
        assert "one\ntwo\nthree\n@main.py" in app.query_one(AgentMessage).raw
        assert str(app.query_one(UserMessage).render()) == f"echo {tag}"

        await pilot.press("up")  # history brings back the placeholder, still expandable
        assert prompt.text == f"echo {tag}"
        assert prompt.expanded_text == f"echo {BIG}@main.py"


async def test_placeholder_edits_as_a_unit(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await pilot.press("a")
        await paste(pilot, BIG)
        await pilot.press("b")
        assert prompt.text == f"a{TAG}b"

        prompt.move_cursor((0, 10))
        await pilot.press("x")  # typing inside lands after it
        assert prompt.text == f"a{TAG}xb"
        await pilot.press("backspace", "backspace")
        assert prompt.text == "ab"
        assert prompt.cursor_location == (0, 1)
        await pilot.press("ctrl+z")
        assert TAG in prompt.text
        assert BIG in prompt.expanded_text

        prompt.text = f"a{TAG}b"
        prompt.move_cursor((0, 1))
        await pilot.press("delete")
        assert prompt.text == "ab"


async def test_large_paste_starting_with_slash_is_not_a_command(
    config: Config, workspace: Path
) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        await paste(pilot, "/usr/bin/a\n/usr/bin/b\n/usr/bin/c")
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(app.query(UserMessage)))
        await wait_for(pilot, lambda: not app.busy)
        assert "nknown command" not in notices(app)


async def test_cancelled_send_restores_the_placeholder(config: Config, workspace: Path) -> None:
    (workspace.parent / "outside.txt").write_text("secret")
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await paste(pilot, BIG + "@../outside.txt")
        await pilot.press("enter")  # a mention hidden in a paste still asks
        await wait_for(pilot, lambda: isinstance(app.screen, AttachmentScreen))
        await pilot.press("escape")
        await wait_for(pilot, lambda: bool(prompt.text))
        assert prompt.text == "[Pasted Text #1, 4 Lines]"
        assert prompt.expanded_text == BIG + "@../outside.txt"


# ------------------------------------------------------------------ copy
async def test_selecting_transcript_text_copies_it(
    config: Config, workspace: Path, copied: list[str]
) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        message = UserMessage("hello brave world")
        await app.mount_entry(message)
        await pilot.pause()
        left = message.content_region.x - message.region.x
        top = message.content_region.y - message.region.y

        await pilot.click(message)
        assert copied == []  # a plain click selects nothing

        await drag(pilot, message, (left, top), (left + 4, top))
        assert copied == ["hello"]
        assert app.focused is prompt  # ready to paste

        app.screen.post_message(events.TextSelected())  # mouse-up, same selection
        await pilot.pause()
        assert copied == ["hello"]

        await asyncio.sleep(0.6)  # outside the previous click's double-click window
        await pilot.click(message, offset=(left, top), times=2)
        await pilot.pause()
        assert copied == ["hello", "hello brave world"]


async def test_tool_diff_can_be_selected(
    config: Config, workspace: Path, copied: list[str]
) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        diff = FileEditToolCallContent(type="diff", path="a.py", old_text="x = 1\n", new_text="y\n")
        tool = ToolCallWidget(
            ToolCallStart(
                session_update="tool_call", tool_call_id="t", title="edit", content=[diff]
            )
        )
        await app.mount_entry(tool)
        tool.apply(ToolCallProgress(session_update="tool_call_update", tool_call_id="t"))
        await pilot.pause()
        body = tool.query_one(".tool-body", Static)
        left = body.content_region.x - body.region.x
        await drag(pilot, body, (left, 3), (left + 20, 4))
        assert copied == ["-x = 1\n+y"]


async def test_prompt_selection_copy_and_cut_expand_pastes(
    config: Config, workspace: Path, copied: list[str]
) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await paste(pilot, BIG)
        left = prompt.content_region.x - prompt.region.x
        top = prompt.content_region.y - prompt.region.y
        await drag(pilot, prompt, (left, top), (left + len(TAG), top))
        assert copied == [BIG]
        prompt.select_all()
        await pilot.press("super+c")
        assert copied == [BIG, BIG]


async def test_cut_then_local_paste(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await pilot.press("super+c")  # nothing selected: no-op
        assert app.clipboard == ""
        await paste(pilot, BIG)
        prompt.select_all()
        await pilot.press("ctrl+x")
        assert prompt.text == ""
        assert app.clipboard == BIG
        await pilot.press("ctrl+v")
        assert prompt.text == "[Pasted Text #2, 3 Lines]"


async def test_copy_also_runs_helpers(
    config: Config, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    async def fake_copy(text: str, _routes: object) -> None:
        ran.append(text)

    def fake_routes(_term: object) -> list[list[str]]:
        return [["helper"]]

    monkeypatch.setattr("honk.tui.app.helper_routes", fake_routes)
    monkeypatch.setattr("honk.tui.app.copy_with_helpers", fake_copy)
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        app.copy_to_clipboard("x")
        await wait_for(pilot, lambda: ran == ["x"])
        assert app.clipboard == "x"
