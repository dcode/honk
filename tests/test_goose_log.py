"""Finding goose's "I'll retry in an hour" in its log (#52)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from honk.agent.goose_log import GooseLog, ProviderWait, cli_log_dir

STARTED = datetime(2026, 12, 29, 21, 40)

# As reported in #52, minus the spans' model attributes.
REPORTED = (
    r'{"timestamp":"2026-12-29T21:48:31.653828Z","level":"WARN","fields":{"message":"Request '
    r"failed, retrying (1/3): RateLimitExceeded { details: \"Daily credit limit exceeded: "
    r"5000000/5000000 credits used. Quota resets in 3h 20m. Need a higher limit? Request an "
    r"increase at https://<llm-proxy-host>/user-ui (provider request id: "
    r'6b5b1081-e0d3-4cce-ae4c-fd523a6dfa9f)\", retry_delay: Some(3600s) }"},'
    r'"target":"oi_kit_provider_types::retry","span":{"session.id":"20261229_2",'
    r'"name":"stream_response_from_provider"},"spans":[{"session.id":"20261229_2","name":"reply"},'
    r'{"gen_ai.operation.name":"chat","name":"chat"}]}'
)
REPORTED_WAIT = ProviderWait(
    seconds=3600,
    details="Daily credit limit exceeded: 5000000/5000000 credits used. Quota resets in 3h 20m. "
    "Need a higher limit? Request an increase at https://<llm-proxy-host>/user-ui "
    "(provider request id: 6b5b1081-e0d3-4cce-ae4c-fd523a6dfa9f)",
)


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("honk.agent.goose_log.POLL_SECONDS", 0.01)


def log_file(root: Path, day: str = "2026-12-29") -> Path:
    path = root / "state" / "logs" / "cli" / day / "20261229_214003.log"
    path.parent.mkdir(parents=True)
    return path


def follow(root: Path) -> GooseLog:
    return GooseLog({"GOOSE_PATH_ROOT": str(root)}, STARTED)


@pytest.mark.parametrize("day", ["2026-12-29", "2026-12-30"])
async def test_finds_the_reported_line(tmp_path: Path, day: str) -> None:
    """Goose names the folder after its start date, which may be just past midnight."""
    log_file(tmp_path, day).write_text(REPORTED + "\n", encoding="utf-8")
    async with asyncio.timeout(5):
        assert await follow(tmp_path).long_wait("20261229_2") == REPORTED_WAIT


async def test_reads_a_line_written_in_two_parts(tmp_path: Path) -> None:
    path = log_file(tmp_path)
    path.write_text(REPORTED[:300], encoding="utf-8")
    found = asyncio.create_task(follow(tmp_path).long_wait("20261229_2"))
    await asyncio.sleep(0.1)
    assert not found.done()
    with path.open("a", encoding="utf-8") as log:
        log.write(REPORTED[300:] + "\n")
    async with asyncio.timeout(5):
        assert await found == REPORTED_WAIT


async def test_an_unreadable_file_doesnt_stop_it(tmp_path: Path) -> None:
    path = log_file(tmp_path)
    path.with_name("not-a-file.log").mkdir()
    found = asyncio.create_task(follow(tmp_path).long_wait("20261229_2"))
    await asyncio.sleep(0.1)  # polled with nothing but the unreadable one there
    path.write_text(REPORTED + "\n", encoding="utf-8")
    async with asyncio.timeout(5):
        assert await found == REPORTED_WAIT


async def test_ignores_text_that_only_quotes_such_a_line(tmp_path: Path) -> None:
    quoted = json.loads(REPORTED)
    quoted["fields"]["message"] = f'tool said: "{quoted["fields"]["message"]}"'
    lines = [json.dumps(quoted), "not JSON: RateLimitExceeded", '{"fields": {}}']
    log_file(tmp_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(follow(tmp_path).long_wait("20261229_2"), 0.3)


def test_log_folder_per_platform(tmp_path: Path) -> None:
    home, other = tmp_path / "home", tmp_path / "other"
    env = {"HOME": str(home)}
    logs = Path("logs", "cli")
    assert cli_log_dir(env, windows=False) == home / ".local/state/goose" / logs
    assert cli_log_dir({**env, "XDG_STATE_HOME": str(other)}, windows=False) == (
        other / "goose" / logs
    )
    assert cli_log_dir({"APPDATA": str(other)}, windows=True) == other / "Block/goose/data" / logs
    for windows in (True, False):
        env = {"APPDATA": str(home), "GOOSE_PATH_ROOT": str(other)}
        assert cli_log_dir(env, windows=windows) == other / "state" / logs
