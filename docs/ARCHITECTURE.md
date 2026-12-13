# Architecture

```text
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
proxy/:         `honk proxy serve` rate-limit proxy (stdlib asyncio HTTP/1.1), see below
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
- **Never block the app's message queue on the agent.** Textual delivers keystrokes through
  the same queue that runs message handlers, so an `await` on an agent request inside a
  handler freezes typing until the agent answers. Prompts and slash commands therefore run
  in workers (`run_prompt`, `run_command`); commands are serialized with a lock so they
  execute in submission order.
- **Render cost scales with screen refreshes, not chunk count.** `AgentMessage` buffers
  chunks and a single background loop appends whatever accumulated while the previous render
  was in flight (one `Markdown.append` per chunk made a 2,000-chunk reply take ~13 s to
  appear). Appends are strictly sequential and `finish()` waits for the loop to drain. We
  don't use Textual's `MarkdownStream`: its `stop()` cancels the render task, leaving an
  in-flight render running detached next to the final flush, so it can return before the
  text is complete (seen as truncated replies on Windows CI). Thought blocks re-render at
  most every 50 ms, and the transcript uses
  `anchor()` instead of a `scroll_end()` per chunk. The update consumer also yields to the
  event loop every ~12 ms during a burst so input and repaints keep running.
- **Client RPCs are an authorization boundary** (ADR-0001). Each `fs/*` / `terminal/*`
  handler checks, in order: `[client]` capability (`method_not_found`), the **Active-Turn
  gate** (no read/write/terminal-create outside a Turn), the workspace path rules, the
  **Protected/Sensitive Path** class (`agent/paths.py`, below), then authorization. Writes and
  new terminals need a matching **Prior Approval** or honk's own
  decision: policy (`auto_approve`, Standing Grant, `--yolo`) or a local prompt showing the
  diff against disk / the command, args, cwd and env. Prior Approvals are recorded when the
  user approves a `session/request_permission`, judged against the tool call as merged from
  all its `tool_call`/`tool_call_update` notifications (`agent/approvals.py`), hold the
  *exact* effect, are single-use and end with the Turn. Turns are bracketed by
  `AgentSession.prompt` → `HonkClient.begin_turn()`/`end_turn()`.
- **Permissions**: auto-approve by tool kind (config), Standing Grants (ADR-0002: keyed on
  `(kind, name)`, directory-scoped for file tools, Turn-scoped for `execute`, listed and
  revoked via `/permissions`), `--yolo`/`/yolo` approves everything. Anything honk approves,
  including the user's "Always", goes to the agent as `allow_once`, so the agent never
  persists rules of its own.
- **Protected and Sensitive Paths** (#13, `agent/paths.py`). A **Protected Path** (git
  `hooks`/`config`/`info` in any `.git`, the repo's git common directory so worktrees and
  submodules are covered, `.gitmodules`, honk's own config, VS Code `User/` settings) is
  refused by `fs/write_text_file` with `invalid_params`, and a mutating
  `session/request_permission` that names one is answered "no" without a prompt, even under
  `--yolo`. A **Sensitive Path** (`.vscode/`, `.idea/`, `.venv/`, `.env*`, `.envrc`) always
  needs a one-off Allow once / Deny: `auto_approve` and Standing Grants don't apply, only
  `--yolo` skips it. A path is classified as given *and* with symlinks resolved (the stricter
  wins), names are case-folded on macOS and Windows, and the git common directory is looked
  up once per session (`ide/git.py::common_dir`). Limit: it covers honk's Client RPCs only,
  not an agent's own file tools.
- **`@mentions` are confined to the workspace** (#14, VULN-06). `agent/prompt.py::parse_mentions`
  classifies each existing mention against the session's `PathPolicy`: it is embedded
  automatically only if, both as typed and with symlinks resolved, it is inside the workspace
  and is not a Credential Path (`PathPolicy.is_credential`), Sensitive Path or Protected Path.
  Otherwise it is a **Flagged mention** with a reason. The TUI previews mentions in the context
  bar as the user types (`📎`/`⚠`) and, on submit, shows `AttachmentScreen` for flagged ones:
  Embed, Link only (`resource_link`, file not read) or Cancel (draft restored; Cancel has
  focus). `--yolo` embeds without asking. The parse shown to the user is the one sent
  (`build_prompt(parts=…)`); only the resolved path is read. Limits: a file swapped between
  submit and send is not re-checked; a link still tells the agent the path, and the agent's own
  tools can read it.
- **Direct exec and Dangerous Variables** (#12, `agent/terminals.py`, `agent/envvars.py`).
  `terminal/create` never uses a shell: `command` + `args` go to `create_subprocess_exec`.
  An agent that sends a whole line with no `args` gets it split into words (`shlex` on POSIX,
  whitespace on Windows; `command_argv`), and the dialog shows that argv as what will run.
  A line using anything only a shell provides (pipes, `;`/`&&`, redirections, `$`/backtick
  expansion, globs, `~`, a leading `NAME=value`; on Windows also quotes, `%`, `^`) is refused
  with `invalid_params` rather than run with a different meaning. The dialog lists every
  requested environment variable. A **Dangerous Variable** (loader `LD_*`/`DYLD_*`, shell
  startup `BASH_ENV`/`ENV`/`ZDOTDIR`/`BASH_FUNC_*`, interpreter `PYTHON*`/`NODE_OPTIONS`/
  `PERL5*`/`RUBYOPT`/`JAVA_TOOL_OPTIONS`, git `GIT_SSH*`/`GIT_CONFIG*`/`GIT_EXEC_PATH`, ...,
  or a `PATH` that differs from honk's) forces a one-off Allow once / Deny that names it,
  for `terminal/create` *and* for a `session/request_permission` whose input carries an
  `env`: `auto_approve`, Standing Grants and Prior Approvals don't apply, only `--yolo`
  skips it. Names are matched case-insensitively on Windows. Limits: the denylist is
  best-effort (programs read many variables); the program name is looked up on honk's own
  `PATH`; on Windows a `.bat`/`.cmd` still runs through `cmd.exe`.
- **Resource caps and context escaping** (#9, VULN-07/VULN-09). `fs/read_text_file`
  (`agent/files.py::read_text_slice`) `stat`s the path before opening it: missing is
  `resource_not_found`; a directory, FIFO, socket or device is `invalid_params` and is never
  opened, so a FIFO can't hang honk (the open is also non-blocking and re-checked with
  `fstat`, in case the path is swapped). It then streams the `line`/`limit` range in
  64 Ki-character pieces, still decoding with `errors="replace"`; lines end at `\n`, `\r\n`
  or `\r`. A response carries at most 1,000,000 UTF-8 bytes: a bigger slice, including a
  whole-file read of a file over 1 MB, is `invalid_params` with a hint naming a `line`/`limit`
  that fits, so memory stays bounded whatever the file. `terminal/create` clamps
  `output_byte_limit` to 1,000,000 bytes (missing or non-positive means 1,000,000). Every value
  honk interpolates into the `<editor-context>` block (paths and the `source` attribute, now
  written `source="vscode"`) goes through `agent/framing.py::escape_framed`: control characters
  (C0 including `\r`/`\n`, DEL, C1, U+2028/9) are removed and `< > & " '` HTML-escaped, so a
  filename can't close the block or forge a line of context. honk's own wording isn't escaped;
  other framed text (e.g. a future `/compact` summary, #37) should use the same helper.
- **fs sandbox**: client `fs/*` requests must be absolute paths inside the workspace unless
  `[fs].allow_outside_workspace`. (Goose's own developer tools edit files directly and are not
  covered by this; they are governed by the permission prompts.)
- **Agent stderr** goes to a per-run log under the platform log dir (`/log` shows it) so an
  unread pipe can never block the agent.
- **MCP Apps are detected, not hosted (yet).** Goose flags a tool result that has an
  interactive UI with `_meta.goose.mcpApp` on its `tool_call_update` (and strips any copy an MCP
  server injects itself). `agent/apps.py` parses it defensively, since it's an unstable extension,
  and the TUI shows a marker plus `/app`. Rendering needs a browser; the planned local bridge and
  its security constraints are in #18.
- **Editor context is advisory**: every provider is best-effort and must never raise into the UI.
  It is sent as an `<editor-context>` text block plus a `resource_link` for the active file
  (links are baseline ACP; embedding is only used for explicit `@mentions` when the agent
  advertises `embeddedContext`).

## Rate-limit proxy (#24, ADR-0003)

```text
goose (honk / Obsidian) ──HTTP──► proxy/server.py ──HTTPS (CONNECT via HTTPS_PROXY)──► gateway
                                   │  proxy/http.py     request/response plumbing
                                   │  proxy/usage.py    estimate request, parse usage (JSON/SSE)
                                   │  proxy/models.py   credit weights from /v1/models (cached)
                                   │  proxy/limiter.py  rpm/tpm/concurrency wait, daily fail-fast
                                   │  proxy/ledger.py   rolling-24h credits in SQLite
                                   └─ GET /__honk/usage ◄── proxy/client.py (status bar, /proxy,
                                                                             `honk proxy status`)
```

- Only `POST` to `metered_paths` is metered; everything else passes through. `/v1/models`
  also refreshes the weights.
- Each request: `inspect_request` → `Limiter.admit(estimate)` → upstream (burst 429 retry) →
  stream back while `UsageTracker` reads usage → `Ticket.finish(actual)`. The `Ticket`
  always releases its concurrency slot, and refunds the estimate if nothing was spent.
- honk with `[proxy] enabled` sets `agent_host_env` (default `OPENAI_HOST`) on the agent
  process, and polls `/__honk/usage` every 15 s for the status bar.
- `honk proxy install-launchd` writes `~/Library/LaunchAgents/dev.honk.proxy.plist`
  (`RunAtLoad`, `KeepAlive`, no environment), so goose outside honk can share the proxy.

## Testing

`tests/fake_agent.py` is a scripted ACP agent built on the SDK's agent side. Session tests
spawn it as a real subprocess; UI tests drive `HonkApp` through Textual's `run_test()` pilot
against the same agent, so the full stack (JSON-RPC, subprocess, widgets) is exercised.
Proxy tests run the real server against a scripted fake gateway on loopback
(`tests/test_proxy_server.py`); limiter tests use a fake clock, so nothing actually waits.
