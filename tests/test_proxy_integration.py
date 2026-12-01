"""The proxy from honk's side (#24): CLI, launchd plist, agent env, status bar, /proxy."""

from __future__ import annotations

import asyncio
import plistlib
import sys
from typing import TYPE_CHECKING, Any

import pytest

from honk import cli
from honk.agent.session import AgentSession, AgentStartError
from honk.config import Config, ProxyConfig
from honk.proxy import cli as proxy_cli
from honk.proxy.client import fetch_usage, fmt_count, model_notes, status_line
from honk.tui import app as app_module
from honk.tui import commands as commands_module
from honk.tui.screens import ModelPickerScreen
from tests.test_app import make_app, notices, wait_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from tests.conftest import RecordingEvents

SNAPSHOT: dict[str, Any] = {
    "limits": {"rpm": 120, "tpm": 500_000, "daily_credits": 5_000_000, "concurrency": 50},
    "used": {"rpm": 100, "tpm": 1000, "daily_credits": 1_250_000, "concurrency": 1},
    "gateway": {},
    "credits_blocked_for": 0,
    "upstream": "https://gw.example",
    "models": {
        "large": {"weights": [2, 8], "tools": True, "lane": "standard"},
        "small": {"weights": [0, 0], "tools": False, "lane": "assist"},
    },
}


def enabled(config: Config) -> Config:
    return config.model_copy(
        update={"proxy": ProxyConfig(enabled=True, upstream="https://gw.example")}
    )


# ----------------------------------------------------------------- formatting
def test_formatting_helpers() -> None:
    assert [fmt_count(n) for n in (5, 9999, 12_345, 2_000_000, 2_500_000)] == [
        "5",
        "9999",
        "12k",
        "2M",
        "2.5M",
    ]
    assert status_line(None) == "proxy: down"
    assert status_line(SNAPSHOT) == "proxy: credits 1.2M/5M (25%) · requests/min 83%"
    assert status_line({"limits": {}, "used": {}}) == "proxy: ok"
    blocked = {**SNAPSHOT, "credits_blocked_for": 1800}
    assert status_line(blocked).endswith("⛔ credits out for 30m")
    assert model_notes(SNAPSHOT) == {
        "large": "credits 2x in / 8x out",
        "small": "free · no tools",
    }
    assert model_notes(None) == {}


async def _serve_once(response: bytes) -> tuple[asyncio.Server, str]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(response)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\n" + b'{"a":1}', {"a": 1}),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n[1]", None),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nnah", None),
        (b"HTTP/1.1 404 Nope\r\nContent-Length: 0\r\n\r\n", None),
    ],
)
async def test_fetch_usage(response: bytes, expected: object) -> None:
    server, url = await _serve_once(response)
    async with server:
        assert await fetch_usage(url) == expected


async def test_fetch_usage_unreachable() -> None:
    server, url = await _serve_once(b"")
    server.close()
    await server.wait_closed()
    assert await fetch_usage(url, timeout=1) is None


# ------------------------------------------------------------------------ CLI
def _fake_fetch(result: dict[str, Any] | None) -> Callable[..., Awaitable[dict[str, Any] | None]]:
    async def fake(*_: object, **__: object) -> dict[str, Any] | None:
        return result

    return fake


def test_status(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(proxy_cli, "fetch_usage", _fake_fetch(None))
    assert cli.main(["proxy", "status"]) == 1
    assert "no proxy answering" in capsys.readouterr().err
    monkeypatch.setattr(
        proxy_cli, "fetch_usage", _fake_fetch({**SNAPSHOT, "credits_blocked_for": 600})
    )
    assert cli.main(["proxy", "status"]) == 0
    err = capsys.readouterr().err
    assert "credits/24h" in err
    assert "free · no tools" in err
    assert "10 min left" in err


def test_serve(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["proxy", "serve"]) == 2
    assert "upstream" in capsys.readouterr().err

    seen: list[ProxyConfig] = []

    async def stop(config: ProxyConfig, *_: object) -> None:
        seen.append(config)
        raise KeyboardInterrupt

    monkeypatch.setattr(proxy_cli, "serve", stop)
    argv = ["proxy", "serve", "--upstream", "https://gw.example", "--listen", "127.0.0.1:9999"]
    assert cli.main([*argv, "-v"]) == 0
    assert seen[0].listen == "127.0.0.1:9999"
    assert proxy_cli.ledger_path().exists()  # in the isolated state dir

    async def busy(*_: object) -> None:
        raise OSError("address in use")

    monkeypatch.setattr(proxy_cli, "serve", busy)
    assert cli.main(argv) == 1
    assert "address in use" in capsys.readouterr().err


def test_serve_rejects_incomplete_custom_tier(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text('[proxy]\nupstream = "https://gw"\n[proxy.limits]\ntier = "custom"\nrpm = 1\n')
    assert cli.main(["-c", str(cfg), "proxy", "serve"]) == 2
    assert "custom" in capsys.readouterr().err


def test_launchd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["proxy", "install-launchd", "--print"]) == 0
    plist = plistlib.loads(capsys.readouterr().out.encode())
    assert plist["ProgramArguments"][-2:] == ["proxy", "serve"]
    assert plist["KeepAlive"] is True
    assert "EnvironmentVariables" not in plist  # never any keys

    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main(["proxy", "install-launchd"]) == 2
    assert cli.main(["proxy", "uninstall-launchd"]) == 2

    calls: list[tuple[str, ...]] = []

    class Done:
        def __init__(self, rc: int) -> None:
            self.returncode, self.stderr = rc, "boom"

    rc = [0]

    def launchctl(*args: str) -> Done:
        calls.append(args)
        return Done(rc[0] if args[0] == "bootstrap" else 0)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(proxy_cli, "_launchctl", launchctl)
    monkeypatch.setattr(proxy_cli, "_gui_domain", lambda: "gui/501")  # no getuid on Windows
    monkeypatch.setattr(proxy_cli.Path, "home", lambda: tmp_path)
    assert cli.main(["proxy", "install-launchd"]) == 0
    assert proxy_cli.launchd_plist_path().exists()
    assert [c[0] for c in calls] == ["bootout", "bootstrap"]
    rc[0] = 1
    assert cli.main(["proxy", "install-launchd"]) == 1
    assert "boom" in capsys.readouterr().err
    assert cli.main(["proxy", "uninstall-launchd"]) == 0
    assert not proxy_cli.launchd_plist_path().exists()


def test_doctor_shows_proxy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text('[agent]\ncommand = ["python3"]\n[proxy]\nenabled = true\n')
    cli.main(["-c", str(cfg), "-C", str(tmp_path), "doctor"])
    assert "http://127.0.0.1:8787 → (no upstream)" in capsys.readouterr().err


# ------------------------------------------------------------------ agent env
async def test_agent_is_pointed_at_the_proxy(
    monkeypatch: pytest.MonkeyPatch, config: Config, workspace: Path, events: RecordingEvents
) -> None:
    seen: dict[str, str] = {}

    def spawn(*_: object, env: dict[str, str], **__: object) -> object:
        seen.update(env)
        raise OSError("stop here")

    monkeypatch.setattr("honk.agent.session.spawn_agent_process", spawn)
    session = AgentSession(enabled(config), workspace, events)
    with pytest.raises(AgentStartError):
        await session.start()
    assert seen["OPENAI_HOST"] == "http://127.0.0.1:8787"


# ------------------------------------------------------------------------- TUI
async def test_status_bar_and_proxy_command(
    monkeypatch: pytest.MonkeyPatch, config: Config, workspace: Path
) -> None:
    result: list[dict[str, Any] | None] = [SNAPSHOT]

    async def fake(*_: object, **__: object) -> dict[str, Any] | None:
        return result[0]

    monkeypatch.setattr(app_module, "fetch_usage", fake)
    monkeypatch.setattr(commands_module, "fetch_usage", fake)
    app = make_app(enabled(config), workspace)
    async with app.run_test(size=(140, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready and app.proxy_usage is not None)
        bar = str(app.query_one("#status-bar").render())
        assert "proxy: credits 1.2M/5M (25%)" in bar

        app.run_command("/proxy")
        await wait_for(pilot, lambda: "requests/min" in notices(app))

        result[0] = None
        app.run_command("/proxy")
        await wait_for(pilot, lambda: "No proxy answering" in notices(app))
        assert "proxy: down" in str(app.query_one("#status-bar").render())

        app.proxy_usage = SNAPSHOT
        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: isinstance(app.screen, ModelPickerScreen))
        labels = "\n".join(
            [str(o.prompt) for o in app.screen.query_one("#model-list").options]  # type: ignore[attr-defined]
        )
        assert "[credits 2x in / 8x out]" in labels
        assert "[free · no tools]" in labels


async def test_proxy_command_when_disabled(config: Config, workspace: Path) -> None:
    app = make_app(config, workspace)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.ready)
        app.run_command("/proxy")
        await wait_for(pilot, lambda: "proxy is off" in notices(app))
        assert "proxy:" not in str(app.query_one("#status-bar").render())
