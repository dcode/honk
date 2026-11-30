"""#25: model picker (Ctrl+O / palette), Shift+Enter newline, Ctrl+D quit confirmation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from acp.schema import (
    SessionConfigOptionSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
)
from textual.widgets import Checkbox, Input, OptionList

from honk import prefs
from honk.config import Config, UiConfig
from honk.tui.app import SKIP_QUIT_CONFIRM, HonkApp
from honk.tui.screens import ModelChoice, ModelPickerScreen, QuitScreen, model_choices
from honk.tui.widgets import PromptInput
from tests.test_app import make_app, notices, wait_for

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot


async def ready(pilot: Pilot[None], app: HonkApp) -> PromptInput:
    await wait_for(pilot, lambda: app.ready)
    prompt = app.query_one(PromptInput)
    prompt.focus()
    return prompt


def model_of(app: HonkApp) -> object:
    option = app.model_option()
    return getattr(option, "current_value", None)


# ------------------------------------------------------------------ newline keys
async def test_newline_keys(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await pilot.press("a", "shift+enter", "b", "alt+enter", "c", "ctrl+j", "d")
        assert prompt.text == "a\nb\nc\nd"
        assert not app.busy  # none of them submitted


# ------------------------------------------------------------------ model picker
async def test_model_picker_keeps_the_prompt(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        await pilot.press(*"half-typed prompt")
        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        options = app.screen.query_one("#model-list", OptionList)
        assert options.option_count == 2
        labels = [str(options.get_option_at_index(i).prompt) for i in range(2)]
        assert labels == ["● Small  (small)", "  Large  (large)"]  # current model marked
        await pilot.press(*"lar")
        assert app.screen.query_one("#model-filter", Input).value == "lar"
        assert options.option_count == 1
        await pilot.press("enter")
        await wait_for(pilot, lambda: model_of(app) == "large")
        assert prompt.text == "half-typed prompt"
        assert app.focused is prompt
        assert "model → large" in notices(app)


async def test_model_picker_arrows_escape_and_same_model(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(app.screen, ModelPickerScreen))
        assert model_of(app) == "small"

        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        await pilot.press("down", "up")  # arrows move the list while the filter has focus
        await pilot.press("enter")  # current model again: nothing to do
        await asyncio.sleep(0.2)
        assert "model →" not in notices(app)

        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        await pilot.press("down", "enter")  # arrow to the other model, then choose it
        await wait_for(pilot, lambda: model_of(app) == "large")


async def test_palette_entry_and_no_model_option(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        commands = {c.title: c for c in app.get_system_commands(app.screen)}
        assert "Switch model" in commands
        commands["Switch model"].callback()
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        await pilot.press("escape")
        await pilot.pause()

        app.session.config_options = []
        await pilot.press("ctrl+o")
        await pilot.pause()
        assert not isinstance(app.screen, ModelPickerScreen)


def test_model_choices_flattens_groups() -> None:
    grouped = SessionConfigOptionSelect(
        id="model",
        name="Model",
        type="select",
        current_value="b",
        options=[
            SessionConfigSelectGroup(
                group="g",
                name="G",
                options=[
                    SessionConfigSelectOption(value="a", name="A", description="first"),
                    SessionConfigSelectOption(value="b", name="B"),
                ],
            )
        ],
    )
    assert model_choices(grouped) == [ModelChoice("a", "A", "first"), ModelChoice("b", "B")]
    assert model_choices(None) == []


# ------------------------------------------------------------------ Ctrl+D
async def test_ctrl_d_deletes_forward_when_prompt_has_text(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        prompt = await ready(pilot, app)
        prompt.text = "abc"
        prompt.move_cursor((0, 1))
        await pilot.press("ctrl+d")
        assert prompt.text == "ac"
        assert not isinstance(app.screen, QuitScreen)


async def test_ctrl_d_confirm_stay_then_quit_and_remember(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        await pilot.press("ctrl+d")
        await wait_for(pilot, lambda: isinstance(app.screen, QuitScreen))
        await pilot.press("n")  # stay
        await wait_for(pilot, lambda: not isinstance(app.screen, QuitScreen))
        assert not prefs.get_bool(SKIP_QUIT_CONFIRM)

        await pilot.press("ctrl+d")
        await wait_for(pilot, lambda: isinstance(app.screen, QuitScreen))
        app.screen.query_one("#quit-dont-ask", Checkbox).value = True
        await pilot.click("#quit-yes")
        await wait_for(pilot, lambda: app.return_code is not None or not app.is_running)
    assert prefs.get_bool(SKIP_QUIT_CONFIRM)

    # Remembered: the next honk quits on Ctrl+D without asking.
    again = make_app(config, workspace)
    async with again.run_test(size=(120, 40)) as pilot:
        await ready(pilot, again)
        await pilot.press("ctrl+d")
        await pilot.pause(0.3)
        assert not isinstance(again.screen, QuitScreen)
    assert again.return_code == 0


async def test_ctrl_d_without_confirmation_from_config(config: Config, workspace: Path) -> None:
    cfg = config.model_copy(update={"ui": UiConfig(confirm_quit=False)})
    app = make_app(cfg, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        await pilot.press("ctrl+d")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, QuitScreen)
    assert app.return_code == 0


async def test_quit_screen_y_quits_without_remembering(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await ready(pilot, app)
        await pilot.press("ctrl+d")
        await wait_for(pilot, lambda: isinstance(app.screen, QuitScreen))
        await pilot.press("y")
        await pilot.pause(0.3)
    assert app.return_code == 0
    assert not prefs.get_bool(SKIP_QUIT_CONFIRM)


# ------------------------------------------------------------------ prefs
def test_prefs_roundtrip_and_bad_file(tmp_path: Path) -> None:
    assert prefs.load() == {}
    assert prefs.set_value("k", True)
    assert prefs.get_bool("k")
    assert prefs.get_bool("missing", default=True)
    prefs.prefs_path().write_text("not json", encoding="utf-8")
    assert prefs.load() == {}
    prefs.prefs_path().write_text("[1]", encoding="utf-8")
    assert prefs.load() == {}
    assert prefs.set_value("n", 3)
    assert not prefs.get_bool("n")  # not a bool → default
