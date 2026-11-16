"""Minimal ACP client: run a goose prompt and steer it from stdin while it works.

Usage:
    uv run acp_steer.py "refactor the parser and run the tests"
Then type lines while it runs; each line is steered into the active run.

Talks JSON-RPC 2.0 over stdio to `goose acp`. Uses the unstable
`_goose/unstable/session/steer` extension method, which may change.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from pathlib import Path
from typing import Any

type Json = dict[str, Any]


class AcpClient:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.active_run_id: str | None = None

    async def _write(self, msg: Json) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self._proc.stdin.drain()

    async def request(self, method: str, params: Json) -> Any:  # noqa: ANN401 - JSON-RPC result
        msg_id = next(self._ids)
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        await self._write(
            {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
        )
        return await fut

    async def read_loop(self) -> None:
        assert self._proc.stdout is not None
        async for raw in self._proc.stdout:
            msg: Json = json.loads(raw)
            if "method" in msg and "id" in msg:  # agent -> client request
                await self._handle_agent_request(msg)
            elif "method" in msg:  # notification
                self._handle_notification(msg)
            elif (fut := self._pending.pop(msg["id"], None)) is not None:
                if "error" in msg:
                    fut.set_exception(RuntimeError(msg["error"]))
                else:
                    fut.set_result(msg.get("result"))

    def _handle_notification(self, msg: Json) -> None:
        if msg["method"] != "session/update":
            return
        update: Json = msg["params"]["update"]
        match update.get("sessionUpdate"):
            case "agent_message_chunk":
                content = update.get("content", {})
                if content.get("type") == "text":
                    print(content["text"], end="", flush=True)
            case "session_info_update":
                goose: Json = update.get("_meta", {}).get("goose", {})
                if "activeRunId" in goose:
                    self.active_run_id = goose["activeRunId"]
                if steer := goose.get("queuedSteer"):
                    print(f"\n[steer queued: {steer['messageId']}]", file=sys.stderr)
            case _:
                pass

    async def _handle_agent_request(self, msg: Json) -> None:
        result: Json | None = None
        if msg["method"] == "session/request_permission":
            options: list[Json] = msg["params"]["options"]
            # Pick the first "allow" option. Replace with a real prompt if you need one.
            chosen = next(
                (o for o in options if o["kind"].startswith("allow")), options[0]
            )
            result = {
                "outcome": {"outcome": "selected", "optionId": chosen["optionId"]}
            }
        if result is None:
            err = {"code": -32601, "message": f"unsupported: {msg['method']}"}
            await self._write({"jsonrpc": "2.0", "id": msg["id"], "error": err})
        else:
            await self._write({"jsonrpc": "2.0", "id": msg["id"], "result": result})


async def steer_from_stdin(client: AcpClient, session_id: str) -> None:
    loop = asyncio.get_running_loop()
    while line := await loop.run_in_executor(None, sys.stdin.readline):
        text = line.strip()
        if not text:
            continue
        if client.active_run_id is None:
            print("[no active run; ignored]", file=sys.stderr)
            continue
        try:
            await client.request(
                "_goose/unstable/session/steer",
                {
                    "sessionId": session_id,
                    "expectedRunId": client.active_run_id,
                    "prompt": [{"type": "text", "text": text}],
                },
            )
        except RuntimeError as exc:  # run ended or id changed
            print(f"[steer rejected: {exc}]", file=sys.stderr)


async def main(prompt: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "goose", "acp", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    client = AcpClient(proc)
    reader = asyncio.create_task(client.read_loop())

    await client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    session: Json = await client.request(
        "session/new", {"cwd": str(Path.cwd()), "mcpServers": []}
    )
    session_id: str = session["sessionId"]

    steerer = asyncio.create_task(steer_from_stdin(client, session_id))
    result = await client.request(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
    )
    print(f"\n[done: {result.get('stopReason')}]", file=sys.stderr)

    steerer.cancel()
    reader.cancel()
    proc.terminate()
    await proc.wait()


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "Say hello."))
