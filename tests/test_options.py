"""Config option lookup and value checking (#31)."""

from __future__ import annotations

import pytest
from acp.schema import (
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
)

from honk.agent.options import (
    Choice,
    InvalidValueError,
    choices,
    find_option,
    resolve_value,
    suggest,
)

MODEL = SessionConfigOptionSelect(
    id="model",
    name="Model",
    category="model",
    type="select",
    current_value="gemini-pro-latest",
    options=[
        SessionConfigSelectOption(value="gemini-pro-latest", name="Gemini Pro (latest)"),
        SessionConfigSelectOption(value="gemini-4-neon", name="Gemini 4 Neon"),
        SessionConfigSelectOption(value="gemini-4-neon-with-tools", name="Neon + tools"),
        SessionConfigSelectOption(value="gpt-oss-120b", name="GPT-OSS 120B"),
    ],
)
GROUPED = SessionConfigOptionSelect(
    id="llm",
    name="LLM",
    category="model",
    type="select",
    current_value="b",
    options=[
        SessionConfigSelectGroup(
            group="g1",
            name="First",
            options=[
                SessionConfigSelectOption(value="a", name="Alpha", description="first"),
                SessionConfigSelectOption(value="b", name="Beta"),
            ],
        ),
        SessionConfigSelectGroup(
            group="g2", name="", options=[SessionConfigSelectOption(value="c", name="Gamma")]
        ),
    ],
)
THINK = SessionConfigOptionBoolean(id="think", name="Think", type="boolean", current_value=False)


def test_choices_flattens_groups() -> None:
    assert choices(GROUPED) == [
        Choice("a", "Alpha", "First", "first"),
        Choice("b", "Beta", "First"),
        Choice("c", "Gamma", "g2"),  # a group with no display name falls back to its id
    ]
    assert choices(THINK) == []


def test_find_option_by_id_then_category() -> None:
    provider = SessionConfigOptionSelect(
        id="provider", name="Provider", type="select", current_value="x", options=[]
    )
    assert find_option([GROUPED, MODEL], "model") is MODEL  # id beats category
    assert find_option([GROUPED, provider], "model") is GROUPED
    assert find_option([GROUPED, provider], "provider") is provider
    assert find_option([GROUPED], "mode") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gemini-4-neon", "gemini-4-neon"),
        ("  gemini-4-neon  ", "gemini-4-neon"),
        ("GEMINI-4-NEON", "gemini-4-neon"),  # case-insensitive value
        ("gpt-oss 120b", "gpt-oss-120b"),  # display name, any case
        ("Neon + tools", "gemini-4-neon-with-tools"),
    ],
)
def test_select_accepts_values_and_names(raw: str, expected: str) -> None:
    assert resolve_value(MODEL, raw) == expected


def test_grouped_select_accepts_any_group() -> None:
    assert resolve_value(GROUPED, "gamma") == "c"


def test_the_reported_flag_is_never_a_value() -> None:
    """The #31 report: the whole string, flag included, went to the agent as the model."""
    with pytest.raises(InvalidValueError, match="'--provider' is a flag, not a model value"):
        resolve_value(MODEL, "--provider openai gemini-4-neon-with-tools")
    with pytest.raises(InvalidValueError, match="is a flag"):
        resolve_value(MODEL, "-p x", custom=True)  # --custom doesn't let flags through


def test_unknown_value_suggests_near_matches() -> None:
    with pytest.raises(InvalidValueError) as err:
        resolve_value(MODEL, "gemini-4-neo")
    assert err.value.suggestions[:2] == ("gemini-4-neon", "gemini-4-neon-with-tools")
    assert str(err.value).startswith("unknown model 'gemini-4-neo'; did you mean `gemini-4-neon`")
    with pytest.raises(InvalidValueError) as err:
        resolve_value(MODEL, "claude-sonnet")
    assert err.value.suggestions == ()
    assert str(err.value) == "unknown model 'claude-sonnet'"


def test_ambiguous_name_lists_the_candidates() -> None:
    option = SessionConfigOptionSelect(
        id="model",
        name="Model",
        type="select",
        current_value="x",
        options=[
            SessionConfigSelectOption(value="Fast", name="fast"),
            SessionConfigSelectOption(value="fast-2", name="FAST"),
        ],
    )
    with pytest.raises(InvalidValueError) as err:
        resolve_value(option, "fast")  # no exact value; two case-insensitive matches
    assert err.value.suggestions == ("Fast", "fast-2")
    assert resolve_value(option, "Fast") == "Fast"  # exact value wins


def test_custom_skips_the_choice_check() -> None:
    assert resolve_value(MODEL, "my-unlisted-model", custom=True) == "my-unlisted-model"


def test_empty_value() -> None:
    with pytest.raises(InvalidValueError, match="no value given for model"):
        resolve_value(MODEL, "  ")


@pytest.mark.parametrize(
    ("raw", "expected"), [("on", True), ("TRUE", True), ("1", True), ("no", False), ("off", False)]
)
def test_boolean_words(raw: str, expected: bool) -> None:
    assert resolve_value(THINK, raw) is expected


def test_boolean_rejects_other_words() -> None:
    """Before #31 any unrecognised word silently meant off."""
    with pytest.raises(InvalidValueError, match="think is on or off, not 'maybe'"):
        resolve_value(THINK, "maybe")


def test_suggest_by_containment_and_limit() -> None:
    known = choices(MODEL)
    assert suggest(known, "neon") == ["gemini-4-neon", "gemini-4-neon-with-tools"]
    assert len(suggest(known, "gemini", limit=2)) == 2
