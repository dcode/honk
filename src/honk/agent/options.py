"""Agent config options (ACP ``configOptions``): finding one, and checking a typed value.

An ACP agent advertises its settings (model, mode, provider, ...) as config options.
A ``select`` option lists its choices, flat or in groups; a ``boolean`` option is on/off.
honk checks what the user typed against those choices *before* calling
``session/set_config_option``, so a typo or a stray flag gets a clear local message
instead of an API error from the agent's provider (#31). ``/model``, ``/config``, the
model picker and session resume (#33) all go through :func:`resolve_value`.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from acp.schema import SessionConfigOptionSelect, SessionConfigSelectGroup

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from honk.agent.session import ConfigOption

_TRUE = frozenset({"1", "true", "on", "yes"})
_FALSE = frozenset({"0", "false", "off", "no"})


@dataclass(frozen=True, slots=True)
class Choice:
    """One value a ``select`` option accepts."""

    value: str
    name: str
    group: str | None = None
    description: str | None = None


class InvalidValueError(ValueError):
    """*raw* isn't a value option *option_id* accepts; ``suggestions`` are near matches."""

    def __init__(
        self, option_id: str, raw: str, suggestions: Sequence[str] = (), *, reason: str = ""
    ) -> None:
        self.option_id = option_id
        self.raw = raw
        self.suggestions = tuple(suggestions)
        msg = reason or f"unknown {option_id} {raw!r}"
        if self.suggestions:
            msg += "; did you mean " + " or ".join(f"`{s}`" for s in self.suggestions) + "?"
        super().__init__(msg)


def find_option(options: Iterable[ConfigOption], key: str) -> ConfigOption | None:
    """The option whose id is *key*, else the first whose category is *key*.

    ``find_option(opts, "model")`` finds Goose's ``model`` option by id and another
    agent's by its ``model`` category.
    """
    options = list(options)
    return next((o for o in options if o.id == key), None) or next(
        (o for o in options if getattr(o, "category", None) == key), None
    )


def choices(option: ConfigOption) -> list[Choice]:
    """Every value a ``select`` option accepts, groups flattened in order; ``[]`` otherwise."""
    if not isinstance(option, SessionConfigOptionSelect):
        return []
    out: list[Choice] = []
    for entry in option.options:
        if isinstance(entry, SessionConfigSelectGroup):
            out += [
                Choice(c.value, c.name, entry.name or entry.group, c.description)
                for c in entry.options
            ]
        else:
            out.append(Choice(entry.value, entry.name, None, entry.description))
    return out


def resolve_value(option: ConfigOption, raw: str, *, custom: bool = False) -> str | bool:
    """The value to send for *option* when the user typed *raw*.

    - A value starting with ``-`` is refused: it's a flag the caller didn't understand,
      never a value (``/model --provider x y``, #31).
    - ``boolean``: ``on/off``, ``true/false``, ``yes/no`` or ``1/0``, any case.
    - ``select``: the exact value; else the one choice whose value or display name
      matches ignoring case. Otherwise :class:`InvalidValueError` with up to three
      near matches.
    - *custom* skips the choice check for a ``select``, for agents whose list isn't
      exhaustive (a model the provider serves but doesn't list). Flags are still refused.
    """
    raw = raw.strip()
    if not raw:
        raise InvalidValueError(option.id, raw, reason=f"no value given for {option.id}")
    if raw.startswith("-"):
        raise InvalidValueError(
            option.id, raw, reason=f"{raw.split()[0]!r} is a flag, not a {option.id} value"
        )
    if not isinstance(option, SessionConfigOptionSelect):
        word = raw.lower()
        if word in _TRUE | _FALSE:
            return word in _TRUE
        raise InvalidValueError(option.id, raw, reason=f"{option.id} is on or off, not {raw!r}")
    if custom:
        return raw
    known = choices(option)
    if any(c.value == raw for c in known):
        return raw
    folded = raw.casefold()
    hits = {c.value for c in known if folded in (c.value.casefold(), c.name.casefold())}
    if len(hits) == 1:
        return hits.pop()
    raise InvalidValueError(option.id, raw, suggest(known, raw) if not hits else sorted(hits))


def suggest(known: Sequence[Choice], raw: str, limit: int = 3) -> list[str]:
    """Up to *limit* choice values close to *raw*: spelling first, then containment."""
    by_key: dict[str, str] = {}
    for c in known:
        by_key.setdefault(c.value.casefold(), c.value)
        by_key.setdefault(c.name.casefold(), c.value)
    folded = raw.casefold()
    close = difflib.get_close_matches(folded, list(by_key), n=limit * 2, cutoff=0.6)
    close += [k for k in by_key if folded in k or (len(k) > 2 and k in folded)]
    out: list[str] = []
    for key in close:
        if (value := by_key[key]) not in out:
            out.append(value)
    return out[:limit]
