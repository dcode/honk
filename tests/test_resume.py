"""Session resume: --continue, --resume, /load and the picker (#33)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from textual.widgets import OptionList

from honk import cli
from honk.agent.grants import StandingGrant
from honk.agent.options import Choice
from honk.agent.session import AgentSession, PastSession
from honk.config import AgentConfig, Config
from honk.tui.app import HonkApp
from honk.tui.resume import Startup, ago, session_choices
from honk.tui.screens import ModelPickerScreen
from honk.tui.widgets import AgentMessage, UserMessage
from tests.test_app import TERM, notices, submit, wait_for

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from tests.conftest import RecordingEvents


def with_env(config: Config, **env: str) -> Config:
    """The fake agent, told which capabilities or sessions to leave out."""
    agent = AgentConfig.model_validate({**config.agent.model_dump(), "env": env})
    return config.model_copy(update={"agent": agent})


def app_for(config: Config, workspace: Path, startup: Startup | None = None) -> HonkApp:
    return HonkApp(config, workspace, TERM, startup=startup)


def model_of(app: HonkApp) -> str | None:
    return app.session.option_value("model")


# ------------------------------------------------------------------ session layer
@pytest.fixture
async def session(
    config: Config, workspace: Path, events: RecordingEvents
) -> AsyncIterator[AgentSession]:
    s = AgentSession(config, workspace, events)
    await s.start()
    await s.new_session()
    yield s
    await s.close()


async def test_list_sessions_follows_cursors(session: AgentSession) -> None:
    assert session.can_list_sessions
    past = await session.list_sessions()  # the fake agent pages one at a time
    assert [p.session_id for p in past] == ["old-2", "old-1"]
    newest = past[0]
    assert newest == PastSession(
        "old-2",
        title="Fix the parser",
        updated_at=datetime(2026, 12, 12, 10, tzinfo=UTC),
        messages=12,
        provider="fake",
        model="large",
    )
    assert past[1].label == "old-1"  # no title or snippet: the id
    assert [p.session_id for p in await session.list_sessions(limit=1)] == ["old-2"]


async def test_new_and_loaded_sessions_start_with_nothing_approved(
    session: AgentSession,
) -> None:
    """ADR-0002: session-scoped Standing Grants belong to one session."""
    grants = session.client.policy.grants
    grants.add(StandingGrant("fetch", "web"))  # session-scoped
    grants.add(StandingGrant("execute", "shell"))  # Turn-scoped
    await session.load_session("old-2")
    assert not len(grants)
    grants.add(StandingGrant("fetch", "web"))
    await session.new_session()
    assert not len(grants)


async def test_load_restores_the_sessions_model(session: AgentSession) -> None:
    await session.choose("model", "slow")
    await session.load_session("old-2")
    assert session.option_value("model") == "large"  # what old-2 last used, like goose


# ------------------------------------------------------------------ pure helpers
def test_ago() -> None:
    now = datetime(2026, 12, 13, 12, tzinfo=UTC)
    assert ago(None, now) == "unknown time"
    assert ago(now - timedelta(seconds=20), now) == "just now"
    assert ago(now - timedelta(minutes=5), now) == "5 min ago"
    assert ago(now - timedelta(hours=3), now) == "3 h ago"
    assert ago(now - timedelta(hours=30), now) == "yesterday"
    assert ago(now - timedelta(days=9), now).startswith("2026-12-0")


def test_session_choices() -> None:
    now = datetime(2026, 12, 13, 12, tzinfo=UTC)
    sessions = [
        PastSession("a", "Fix the parser", now - timedelta(hours=2), 12, "google", "gemini"),
        PastSession("b", None, None, 1, None, "m", snippet="why does\nthe " + "x" * 80),
    ]
    first, second = session_choices(sessions, now)
    assert first == Choice("a", "Fix the parser", None, "2 h ago · 12 messages · google/gemini")
    assert second.description == "unknown time · 1 message · m"
    assert second.name.startswith("why does the xxx")  # one line
    assert len(second.name) == 60
    assert second.name.endswith("…")


# ------------------------------------------------------------------ command line
def test_cli_flags() -> None:
    parse = cli.build_parser().parse_args
    args = parse(["--continue", "--model", "large", "--provider", "other"])
    assert (args.continue_last, args.resume, args.model, args.provider) == (
        True,
        None,
        "large",
        "other",
    )
    assert parse(["--resume"]).resume == ""
    assert parse(["-r", "old-2"]).resume == "old-2"
    assert parse([]).resume is None
    with pytest.raises(SystemExit):
        parse(["--continue", "--resume", "x"])  # one or the other


def test_main_passes_startup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[Startup] = []

    def fake_run(self: HonkApp, *, inline: bool) -> None:
        seen.append(self.startup)

    monkeypatch.setattr("honk.tui.app.HonkApp.run", fake_run)
    assert cli.main(["--no-ide", "-C", str(tmp_path), "-r", "old-2", "--model", "m"]) == 0
    assert seen == [Startup(resume="old-2", model="m")]


# ------------------------------------------------------------------ in the app
async def test_continue_resumes_the_newest_session(config: Config, workspace: Path) -> None:
    app = app_for(config, workspace, Startup(continue_last=True))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        assert app.session.session_id == "old-2"
        assert "Resumed session old-2 on fake · large" in notices(app)
        assert app.query(UserMessage)  # the history replayed into the transcript


async def test_continue_with_no_past_session(config: Config, workspace: Path) -> None:
    app = app_for(with_env(config, FAKE_SESSIONS="none"), workspace, Startup(continue_last=True))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        assert "No past session in this workspace; started a new one." in notices(app)
        assert app.session.session_id == "sess-1"


async def test_resume_id_then_switch_model_and_provider(config: Config, workspace: Path) -> None:
    startup = Startup(resume="old-2", provider="other", model="o-max")
    app = app_for(config, workspace, startup)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        out = notices(app)
        assert "Resumed session old-2 on fake · large" in out  # what it was
        assert "provider → other · model o-max" in out  # what it is now
        assert app.session.session_id == "old-2"
        await submit(pilot, "hello")  # the next prompt goes to the resumed session
        await wait_for(pilot, lambda: not app.busy and bool(app.query(AgentMessage)))
        assert app.session.session_id == "old-2"


async def test_resume_unknown_id_starts_new(config: Config, workspace: Path) -> None:
    app = app_for(config, workspace, Startup(resume="missing", model="larg"))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        out = notices(app)
        assert "Couldn't resume missing: Session not found: missing" in out
        assert app.session.session_id == "sess-1"
        assert "unknown model 'larg'; did you mean `large`?" in out  # checked, not sent


async def test_model_flag_without_resume(config: Config, workspace: Path) -> None:
    app = app_for(config, workspace, Startup(model="large"))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        assert model_of(app) == "large"
        assert app.session.session_id == "sess-1"


async def test_agent_without_load_or_list(config: Config, workspace: Path) -> None:
    cfg = with_env(config, FAKE_CAPS="noload nolist")
    app = app_for(cfg, workspace, Startup(resume="old-2"))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        assert "This agent can't resume sessions (no session/load)" in notices(app)
        assert app.session.session_id == "sess-1"
        await submit(pilot, "/load")
        await wait_for(pilot, lambda: "can't list past sessions. Usage: /load" in notices(app))
    app = app_for(cfg, workspace, Startup(continue_last=True))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        assert "can't list past sessions; resume one by id" in notices(app)


async def test_bare_resume_opens_the_picker(config: Config, workspace: Path) -> None:
    app = app_for(config, workspace, Startup(resume="", model="small"))
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        assert app.session.session_id == "sess-1"  # usable meanwhile
        options = app.screen.query_one("#model-list", OptionList)
        await wait_for(pilot, lambda: options.option_count == 2)
        labels = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        assert labels[0].startswith("  Fix the parser  (old-2) — ")
        assert labels[0].endswith(" · 12 messages · fake/large")
        await pilot.press(*"parser", "enter")
        await wait_for(
            pilot, lambda: app.session.session_id == "old-2" and model_of(app) == "small"
        )
        assert "model → small" in notices(app)  # --model applied after the resume


async def test_load_picker_and_escape(config: Config, workspace: Path) -> None:
    app = app_for(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        app.session.client.policy.grants.add(StandingGrant("fetch", "web"))
        await submit(pilot, "/load")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        await pilot.press("escape")  # keeps the current session
        await wait_for(pilot, lambda: not isinstance(app.screen, ModelPickerScreen))
        assert app.session.session_id == "sess-1"
        assert len(app.session.client.policy.grants) == 1

        await submit(pilot, "/load")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        await pilot.press("down", "enter")  # the second entry: old-1
        await wait_for(pilot, lambda: app.session.session_id == "old-1")
        assert not len(app.session.client.policy.grants)  # nothing earlier is approved
        assert "Nothing earlier is approved." in notices(app)


async def test_load_picker_with_no_sessions(config: Config, workspace: Path) -> None:
    app = app_for(with_env(config, FAKE_SESSIONS="none"), workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        await submit(pilot, "/load")
        await wait_for(
            pilot, lambda: "No past session in this workspace to resume." in notices(app)
        )
