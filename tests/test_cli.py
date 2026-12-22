from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from honk import cli
from honk.config import Config, default_config_path

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_doctor_missing_agent(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    rc = cli.main(["--agent", "no-such-agent-xyz", "-C", str(tmp_path), "doctor"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "NOT FOUND" in err
    assert "terminal host" in err


def test_doctor_ok(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    rc = cli.main(["--agent", f"{sys.executable} -V", "-C", str(tmp_path), "doctor"])
    assert rc == 0


def test_init_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["init-config"]) == 0
    assert default_config_path().exists()
    assert cli.main(["init-config"]) == 1
    assert cli.main(["init-config", "--force"]) == 0


def test_bad_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[agent\n")
    assert cli.main(["-c", str(bad), "doctor"]) == 2
    assert cli.main(["-c", str(tmp_path / "missing.toml"), "doctor"]) == 2


def test_overrides() -> None:
    args = cli.build_parser().parse_args(["--agent", "x y", "--no-ide", "--yolo", "--inline"])
    cfg = cli.apply_overrides(Config(), args)
    assert cfg.agent.command == ["x", "y"]
    assert cfg.ide.mode == "off"
    assert cfg.permissions.yolo
    assert cfg.ui.inline
    untouched = cli.apply_overrides(Config(), cli.build_parser().parse_args([]))
    assert untouched == Config()


def test_main_runs_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran: dict[str, object] = {}

    def fake_run(self: object, *, inline: bool) -> None:
        ran["inline"] = inline

    monkeypatch.setattr("honk.tui.app.HonkApp.run", fake_run)
    monkeypatch.setattr("honk.title.setproctitle", lambda _title: None)  # pyright: ignore[reportUnknownLambdaType]
    assert cli.main(["--no-ide", "--inline", "-C", str(tmp_path)]) == 0
    assert ran == {"inline": True}
