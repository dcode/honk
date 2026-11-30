"""Small persistent UI preferences (e.g. "don't ask again" choices).

Kept apart from the user's ``config.toml``: honk never rewrites the user's config
file. Stored as JSON in the platform state dir, overridable with ``$HONK_STATE_DIR``.
Every read and write is best-effort and never raises into the UI.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import cast

from platformdirs import user_state_path

log = logging.getLogger(__name__)


def state_dir() -> Path:
    if env := os.environ.get("HONK_STATE_DIR"):
        return Path(env).expanduser()
    return user_state_path("honk", appauthor=False)


def prefs_path() -> Path:
    return state_dir() / "prefs.json"


def load() -> dict[str, object]:
    try:
        data = json.loads(prefs_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast("dict[str, object]", data) if isinstance(data, dict) else {}


def get_bool(key: str, *, default: bool = False) -> bool:
    value = load().get(key, default)
    return value if isinstance(value, bool) else default


def set_value(key: str, value: object) -> bool:
    """Store one preference; returns False (and logs) if it couldn't be saved."""
    data = load()
    data[key] = value
    path = prefs_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        log.exception("could not save preference %s", key)
        return False
    return True
