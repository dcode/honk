from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from honk.config import EXAMPLE_CONFIG, Config, default_config_path, load_config

if TYPE_CHECKING:
    from pathlib import Path


def test_defaults_without_file() -> None:
    cfg = load_config()
    assert cfg.agent.command == ["goose", "acp"]
    assert "read" in cfg.permissions.auto_approve
    assert cfg.ide.mode == "auto"


def test_explicit_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.toml")


def test_example_config_parses(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    assert load_config(p) == Config()


def test_string_command_is_split(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text('[agent]\ncommand = "goose acp --with-builtin developer"\n')
    assert load_config(p).agent.command == ["goose", "acp", "--with-builtin", "developer"]


def test_unknown_keys_rejected(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text("[agent]\nbogus = 1\n")
    with pytest.raises(ValidationError):
        load_config(p)


def test_bad_tool_kind_rejected() -> None:
    with pytest.raises(ValidationError):
        Config.model_validate({"permissions": {"auto_approve": ["nuke"]}})


def test_honk_config_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HONK_CONFIG", str(tmp_path / "x.toml"))
    assert default_config_path() == tmp_path / "x.toml"
    monkeypatch.delenv("HONK_CONFIG")
    assert default_config_path().name == "config.toml"


def test_default_auto_approve_excludes_fetch() -> None:
    assert Config().permissions.auto_approve == ["read", "search", "think"]


def test_example_config_excludes_fetch() -> None:
    import tomllib

    from honk.config import EXAMPLE_CONFIG

    cfg = tomllib.loads(EXAMPLE_CONFIG)
    assert cfg["permissions"]["auto_approve"] == ["read", "search", "think"]
    assert "169.254.169.254" in EXAMPLE_CONFIG
