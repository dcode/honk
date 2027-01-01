"""``honk proxy serve|status|install-launchd|uninstall-launchd`` (#24)."""

from __future__ import annotations

import asyncio
import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from rich.table import Table

from honk import prefs
from honk.config import default_config_path, log_dir
from honk.proxy.client import fetch_usage, fmt_count, model_notes, rows
from honk.proxy.ledger import CreditLedger
from honk.proxy.limiter import Limiter, fmt_wait
from honk.proxy.models import ModelCatalog
from honk.proxy.server import serve

if TYPE_CHECKING:
    import argparse

    from rich.console import Console

    from honk.config import ProxyConfig

LAUNCHD_LABEL = "dev.honk.proxy"


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:  # pyright: ignore[reportPrivateUsage]
    proxy = sub.add_parser("proxy", help="local rate-limit proxy for the LLM gateway")
    actions = proxy.add_subparsers(dest="proxy_command", required=True)
    s = actions.add_parser("serve", help="run the proxy in the foreground")
    s.add_argument("--upstream", help="gateway base URL (overrides [proxy] upstream)")
    s.add_argument("--listen", help="loopback host:port (overrides [proxy] listen)")
    s.add_argument("-v", "--verbose", action="store_true", help="log every request")
    actions.add_parser("status", help="show the running proxy's usage and limits")
    i = actions.add_parser("install-launchd", help="run the proxy at login (macOS)")
    i.add_argument("--print", action="store_true", help="print the plist instead of installing")
    actions.add_parser("uninstall-launchd", help="remove the login agent (macOS)")


def ledger_path() -> Path:
    return prefs.state_dir() / "proxy-ledger.sqlite"


def models_cache_path() -> Path:
    return prefs.state_dir() / "proxy-models.json"


def build(config: ProxyConfig) -> tuple[Limiter, ModelCatalog, CreditLedger]:
    ledger = CreditLedger(ledger_path())
    limiter = Limiter(
        config.limits.resolved(),
        safety_margin=config.safety_margin,
        max_wait=config.max_wait,
        ledger=ledger,
    )
    catalog = ModelCatalog(dict(config.multipliers), models_cache_path(), limiter.clock)
    return limiter, catalog, ledger


def cmd_serve(config: ProxyConfig, args: argparse.Namespace, console: Console) -> int:
    updates: dict[str, object] = {}
    if args.upstream:
        updates["upstream"] = args.upstream
    if args.listen:
        updates["listen"] = args.listen
    if updates:
        config = config.model_validate({**config.model_dump(), **updates})
    if not config.upstream:
        console.print("[red]set [proxy] upstream in the config, or pass --upstream[/red]")
        return 2
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("honk.proxy").setLevel(logging.INFO)
    try:
        limits = config.limits.resolved()
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    limiter, catalog, ledger = build(config)
    console.print(
        f"honk proxy on {config.base_url} → {config.upstream}  "
        + "  ".join(f"{k}={fmt_count(v)}" for k, v in limits.items())
    )
    try:
        asyncio.run(serve(config, limiter, catalog))
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        console.print(f"[red]cannot listen on {config.listen}: {exc}[/red]")
        return 1
    finally:
        ledger.close()
    return 0


def cmd_status(config: ProxyConfig, console: Console) -> int:
    snap = asyncio.run(fetch_usage(config.base_url))
    if snap is None:
        console.print(f"[red]no proxy answering on {config.base_url}[/red]")
        return 1
    t = Table(title=f"honk proxy {config.base_url} → {snap.get('upstream', '?')}")
    t.add_column("limit")
    t.add_column("used", justify="right")
    t.add_column("of", justify="right")
    t.add_column("", justify="right")
    for label, used, limit in rows(snap):
        share = f"{used / limit:.0%}" if limit else ""
        t.add_row(label, fmt_count(used), fmt_count(limit) if limit else "—", share)
    console.print(t)
    if blocked := float(snap.get("credits_blocked_for") or 0):
        console.print(f"[red]gateway reported credits exhausted; {fmt_wait(blocked)} left[/red]")
    if notes := model_notes(snap):
        m = Table(title="models")
        m.add_column("model")
        m.add_column("cost")
        for model_id, note in sorted(notes.items()):
            m.add_row(model_id, note)
        console.print(m)
    return 0


# ------------------------------------------------------------------- launchd
def launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def launchd_plist(config_path: Path) -> bytes:
    """The login agent. Holds no secrets: clients send their own API keys."""
    logs = log_dir()
    payload: dict[str, object] = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            sys.executable,
            "-m",
            "honk",
            "--config",
            str(config_path),
            "proxy",
            "serve",
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "proxy.log"),
        "StandardErrorPath": str(logs / "proxy.log"),
    }
    return plistlib.dumps(payload)


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"  # macOS only; callers check sys.platform first


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def cmd_install_launchd(args: argparse.Namespace, console: Console) -> int:
    plist = launchd_plist(args.config or default_config_path())
    if args.print:
        sys.stdout.write(plist.decode())
        return 0
    if sys.platform != "darwin":
        console.print("[red]launchd is macOS only (use --print to see the plist)[/red]")
        return 2
    path = launchd_plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    log_dir().mkdir(parents=True, exist_ok=True)
    path.write_bytes(plist)
    domain = _gui_domain()
    _launchctl("bootout", f"{domain}/{LAUNCHD_LABEL}")  # replace a running copy
    result = _launchctl("bootstrap", domain, str(path))
    if result.returncode != 0:
        console.print(f"[red]launchctl bootstrap failed: {result.stderr.strip()}[/red]")
        return 1
    console.print(f"installed {path}; logs in {log_dir() / 'proxy.log'}")
    return 0


def cmd_uninstall_launchd(console: Console) -> int:
    if sys.platform != "darwin":
        console.print("[red]launchd is macOS only[/red]")
        return 2
    path = launchd_plist_path()
    _launchctl("bootout", f"{_gui_domain()}/{LAUNCHD_LABEL}")
    path.unlink(missing_ok=True)
    console.print(f"removed {path}")
    return 0


def run(config: ProxyConfig, args: argparse.Namespace, console: Console) -> int:
    match args.proxy_command:
        case "serve":
            return cmd_serve(config, args, console)
        case "status":
            return cmd_status(config, console)
        case "install-launchd":
            return cmd_install_launchd(args, console)
        case _:
            return cmd_uninstall_launchd(console)
