"""Command-line entry point."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
from dataclasses import replace
from pathlib import Path

from rich.console import Console
from rich.table import Table

from honk import __version__
from honk.config import EXAMPLE_CONFIG, Config, default_config_path, load_config, log_dir
from honk.environment import detect
from honk.ide import collect_context
from honk.proxy import cli as proxy_cli
from honk.title import terminal_title


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="honk", description="Terminal UI for Goose and other ACP agents."
    )
    p.add_argument("--version", action="version", version=f"honk {__version__}")
    p.add_argument("-c", "--config", type=Path, help="config file (default: %(default)s)")
    p.add_argument("-C", "--cwd", type=Path, default=Path.cwd(), help="workspace directory")
    p.add_argument("--agent", help='agent command line, e.g. "goose acp" (overrides config)')
    p.add_argument("--inline", action="store_true", default=None, help="run inline, not fullscreen")
    p.add_argument("--no-ide", action="store_true", help="disable editor context detection")
    p.add_argument("--yolo", action="store_true", help="auto-approve every tool call")
    resume = p.add_argument_group("sessions")
    which = resume.add_mutually_exclusive_group()
    which.add_argument(
        "--continue",
        dest="continue_last",
        action="store_true",
        help="resume the newest session in this workspace",
    )
    which.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const="",
        metavar="ID",
        help="resume session ID, or pick one of this workspace's past sessions",
    )
    resume.add_argument("--model", help="start on this model (checked against the agent's list)")
    resume.add_argument("--provider", help="start on this provider (the agent's provider option)")

    sub = p.add_subparsers(dest="command")
    sub.add_parser("doctor", help="print detected environment and configuration")
    init = sub.add_parser("init-config", help="write an example config file")
    init.add_argument("--force", action="store_true")
    proxy_cli.add_parser(sub)
    return p


def apply_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    if args.agent:
        cfg = cfg.model_copy(
            update={
                "agent": cfg.agent.model_validate({**cfg.agent.model_dump(), "command": args.agent})
            }
        )
    if args.no_ide:
        cfg = cfg.model_copy(update={"ide": cfg.ide.model_copy(update={"mode": "off"})})
    if args.yolo:
        cfg = cfg.model_copy(
            update={"permissions": cfg.permissions.model_copy(update={"yolo": True})}
        )
    if args.inline is not None:
        cfg = cfg.model_copy(update={"ui": cfg.ui.model_copy(update={"inline": args.inline})})
    return cfg


def doctor(cfg: Config, cwd: Path, console: Console) -> int:
    term = detect(editor_cli_override=cfg.ide.cli)
    snap = asyncio.run(collect_context(cwd, cfg.ide, term))
    agent_exe = shutil.which(cfg.agent.command[0])

    t = Table(title=f"honk {__version__} doctor", show_header=False)
    t.add_column(style="bold")
    t.add_column()
    t.add_row("python", sys.version.split()[0])
    t.add_row("config", str(default_config_path()))
    t.add_row("logs", str(log_dir()))
    t.add_row("agent command", " ".join(cfg.agent.command))
    t.add_row("agent resolved", agent_exe or "[red]NOT FOUND on PATH[/red]")
    t.add_row("terminal host", f"{term.host.value} {term.host_version or ''}".strip())
    t.add_row("os", term.os_name)
    t.add_row("badges", ", ".join(term.badges()) or "—")
    t.add_row("editor cli", term.editor_cli or "—")
    t.add_row("ide mode", cfg.ide.mode)
    if cfg.proxy.enabled:
        t.add_row("proxy", f"{cfg.proxy.base_url} → {cfg.proxy.upstream or '(no upstream)'}")
    t.add_row("context source", snap.source + (f" ({snap.detail})" if snap.detail else ""))
    t.add_row("active editor", str(snap.active or "—"))
    t.add_row("open editors", str(len(snap.editors)))
    t.add_row("modified files", str(len(snap.modified)))
    for note in term.notes:
        t.add_row("note", note)
    console.print(t)
    return 0 if agent_exe else 1


def init_config(force: bool, console: Console) -> int:
    path = default_config_path()
    if path.exists() and not force:
        console.print(f"[yellow]{path} already exists (use --force)[/yellow]")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    console.print(f"wrote {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    console = Console(stderr=True)
    try:
        cfg = apply_overrides(load_config(args.config), args)
    except FileNotFoundError as exc:
        console.print(f"[red]config not found: {exc}[/red]")
        return 2
    except ValueError as exc:  # pydantic.ValidationError / TOML errors
        console.print(f"[red]invalid config:[/red] {exc}")
        return 2
    cwd: Path = args.cwd.expanduser().resolve()

    match args.command:
        case "doctor":
            return doctor(cfg, cwd, console)
        case "init-config":
            return init_config(args.force, console)
        case "proxy":
            return proxy_cli.run(cfg.proxy, args, console)
        case _:
            pass

    from honk.tui import HonkApp  # noqa: PLC0415 - keep `doctor` fast
    from honk.tui.resume import Startup  # noqa: PLC0415
    from honk.tui.terminal_input import tolerant_input  # noqa: PLC0415

    term = detect(editor_cli_override=cfg.ide.cli)
    if cfg.ide.mode == "off":
        term = replace(term, notes=[])
    startup = Startup(
        resume=args.resume,
        continue_last=args.continue_last,
        model=args.model,
        provider=args.provider,
    )
    app = HonkApp(cfg, cwd, term, startup=startup)
    with terminal_title(), tolerant_input(app.legacy_mouse_seen):
        app.run(inline=cfg.ui.inline)
    return app.return_code or 0
