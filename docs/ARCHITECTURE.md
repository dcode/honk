# Architecture

```
cli.py ──► tui/app.py (HonkApp, Textual) ──implements──► agent/client.py::ClientEvents
                │                                           ▲
                ├─ tui/commands.py   slash commands         │ callbacks
                ├─ tui/widgets.py    transcript widgets     │
                ├─ tui/screens.py    permission modal       │
                │                                           │
                ├─► agent/session.py (AgentSession) ──spawns──► `goose acp` (stdio JSON-RPC)
                │       └─ agent/client.py (HonkClient: fs/*, terminal/*, permissions, updates)
                │             └─ agent/terminals.py (TerminalManager)
                ├─► agent/prompt.py   text + @mentions + editor context → ACP content blocks
                └─► ide/collect.py    EditorSnapshot  ◄── ide/vscode.py (state.vscdb)
                                                      ◄── ide/git.py (git status)
environment.py: TerminalEnv from env vars (VS Code/Cursor/SSH/WSL/tmux…, editor CLI path)
config.py:      pydantic models loaded from TOML
```

## Key decisions

- **Official ACP SDK** (`agent-client-protocol` on PyPI, imported as `acp`) for transport and
  schema. We implement the `Client` role by duck typing (`HonkClient`); the SDK dispatches by
  method name and returns `method_not_found` for anything we don't implement.
- **UI decoupled through `ClientEvents`** so the client/session layer is tested without Textual
  (`tests/conftest.py::RecordingEvents`).
- **Session updates are serialized.** The SDK runs each incoming notification in its own task;
  awaiting handlers (streaming markdown) would interleave and reorder chunks. `HonkClient`
  enqueues synchronously and a single consumer applies updates in order. After a prompt (or
  `session/load`) returns, `drain_updates()` waits for the queue to empty *and* a short quiet
  period, because agents can put the response on the wire before queued notifications.
- **Permissions**: auto-approve by tool kind (config), "allow always" remembered per
  `(kind, tool name)` for the session, `--yolo`/`/yolo` approves everything. We always pick
  `allow_once` when auto-approving so the agent never persists rules on our behalf.
- **fs sandbox**: client `fs/*` requests must be absolute paths inside the workspace unless
  `[fs].allow_outside_workspace`. (Goose's own developer tools edit files directly and are not
  covered by this; they are governed by the permission prompts.)
- **Agent stderr** goes to a per-run log under the platform log dir (`/log` shows it) so an
  unread pipe can never block the agent.
- **Editor context is advisory**: every provider is best-effort and must never raise into the UI.
  It is sent as an `<editor-context>` text block plus a `resource_link` for the active file
  (links are baseline ACP; embedding is only used for explicit `@mentions` when the agent
  advertises `embeddedContext`).

## Testing

`tests/fake_agent.py` is a scripted ACP agent built on the SDK's agent side. Session tests
spawn it as a real subprocess; UI tests drive `HonkApp` through Textual's `run_test()` pilot
against the same agent, so the full stack (JSON-RPC, subprocess, widgets) is exercised.
