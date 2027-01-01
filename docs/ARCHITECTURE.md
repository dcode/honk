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
- **The terminal can forget honk's mouse mode** (`tui/terminal_input.py`). When VS Code
  reconnects a window it restores mouse tracking but not the SGR encoding (`?1006`), so reports
  arrive as `ESC [ M` plus three raw bytes, which aren't UTF-8 from column 96 on. Textual 8.2.8
  decodes input strictly and crashed. `tolerant_input()` swaps the decoder that both POSIX
  drivers look up for `InputDecoder`, which lets Textual's parser drop those reports, and honk
  re-sends `?1006h` for each one, so the mouse works again after the first movement. It patches a
  module name because Textual has no hook there; if that name goes away it does nothing. It can go
  once Textualize/textual#6456 is fixed *and* VS Code ships a fix for xtermjs/xterm.js#6333 (the
  first alone stops the crash but leaves the mouse dead).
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
  or `\r`, each returned as `\n` (as universal newlines did before). A response carries at
  most 1,000,000 UTF-8 bytes: a bigger slice, including a whole-file read of a file over 1 MB,
  is `invalid_params` with a hint naming a `line`/`limit` that fits, so memory stays bounded
  whatever the file. `terminal/create` clamps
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
- **A used-up quota ends the Turn** (#52). Goose answers a provider's 429 by sleeping for its
  `Retry-After`, capped at an hour, before each of three retries, and says so only in its own log
  file: nothing over ACP, nothing on stderr. `agent/goose_log.py` follows that log
  (`logs/cli/<start date>/*.log` in goose's state dir) for the length of a Turn. When goose
  announces a **Provider wait** of more than two minutes for this session, `AgentSession.prompt`
  sends `session/cancel` and raises `ProviderWaitError` with the provider's own text. Shorter
  waits (per-minute limits) are left to goose, and so are its background calls, such as naming
  the session, which log no session id. Behind the rate-limit proxy this isn't needed: a credit
  429 has no `Retry-After` there (ADR-0003), so goose itself gives up within seconds. Limits: the
  log's path and wording are goose internals (read from 1.61.1, same in 1.64.0; its Vertex AI
  provider has a retry loop of its own with other wording). The log of a goose in a container or on
  another host can't be seen, and with `RUST_LOG=warn` or less in goose's environment the log lacks
  the session id. In all of these the old behaviour remains: the spinner runs until Esc.
- **MCP Apps are detected, not hosted (yet).** Goose flags a tool result that has an
  interactive UI with `_meta.goose.mcpApp` on its `tool_call_update` (and strips any copy an MCP
  server injects itself). `agent/apps.py` parses it defensively, since it's an unstable extension,
  and the TUI shows a marker plus `/app`. Rendering needs a browser; the planned local bridge and
  its security constraints are in #18.
- **Config values are checked before they're sent** (#31). `agent/options.py` is the one place
  that finds a config option (`find_option`: by id, then by category) and turns typed text into
  the value to send (`resolve_value`): exact value, else a unique case-insensitive match on value
  or display name, with near-match suggestions otherwise. Anything starting with `-` is a flag,
  never a value; booleans take on/off words only. `/model`, `/config`, the `Ctrl+O` picker and
  session resume (#33) all use it, so `session/set_config_option` only ever gets an advertised
  value, unless `--custom` says the agent's list isn't exhaustive.
- **Provider switches happen in place** (#32). `AgentSession.switch_provider(provider, model)`
  sets the agent's `provider` config option, then checks the model against the *new*
  provider's list (it isn't known before) and sets it. Goose 1.61.1 switches the session's
  provider in-process: same session id, conversation kept, its global default untouched; its
  `session/load` restores the provider the session last used. Session resume (#33) reuses
  this call after a load. If the provider switches but the model is refused, the notice says
  the provider did change. Agents without a `provider` option get a "set it in `[agent] env`
  and restart" notice; a restart-and-`session/load` fallback for them is future work. Agent
  errors are shown through `agent_error_text`, which surfaces the JSON-RPC `data` (where Goose
  puts the reason) instead of "Internal error". With the rate-limit proxy on, a switch to a
  provider that doesn't use `[proxy] agent_host_env` simply bypasses the proxy.
- **Session resume uses the agent's own store** (#33). honk keeps no history or index: the
  picker and `--continue` come from `session/list` for the workspace (paged; Goose adds title,
  message count, provider, model and, on request, the last message), and a session comes back
  with `session/load`, which replays it. Goose 1.61.1 has no `session/resume`, and a replay is
  what a fresh transcript needs, so honk always loads. `--continue`/`--resume <id>` load before
  any `session/new`; failing that (unknown id, no `loadSession`, no `session/list`) honk says
  why and starts a new session. A bare `--resume` starts a new session first and opens the
  picker over it, so Esc leaves a usable session. `--model`/`--provider` apply afterwards via
  `choose`/`switch_provider` (#31, #32). `HonkClient.reset_session()` runs on every
  `session/new` and `session/load`: Turn state, Prior Approvals and *all* Standing Grants,
  session-scoped ones included, are dropped (ADR-0002), so neither `/new` nor a resume
  inherits approvals; replayed tool calls never create any. `/yolo` is a setting of the honk
  run, not a grant, and stays.
- **Editor context is advisory**: every provider is best-effort and must never raise into the UI.
  It is sent as an `<editor-context>` text block plus a `resource_link` for the active file
  (links are baseline ACP; embedding is only used for explicit `@mentions` when the agent
  advertises `embeddedContext`).

## Threat model (#1, #15)

This section says what honk defends against, where its boundaries are, and what each
control does *not* cover. Terms are as in `GLOSSARY.md`; the decisions behind them are in
ADR-0001 (Client RPCs are an authorization boundary) and ADR-0002 (Standing Grants). Keep
the status column of the controls table in step with the code when a control changes.

### What is at stake

- **Files on the user's machine:** source in the workspace, and above all files that run
  code or hold secrets: git hooks and config, editor settings, `.env*`, `~/.ssh`, `~/.aws`.
- **Commands run as the user**, with the user's environment (tokens in env vars included).
- **Credentials reachable from the network position of the machine**, such as cloud
  instance metadata (`169.254.169.254`) and internal services.
- **The user's attention.** Every approval is a decision made on what honk shows; a
  dialog that hides or summarizes the real effect turns an approval into a blind one.

### Deployment topologies

#### Local subprocess agent (default: `goose acp`)

The agent runs as the user's own OS user, with the user's files, network and environment.
It doesn't need honk to do damage: its own tools (Goose's developer extension, MCP
servers) read, write and run commands directly. honk can't contain it, and doesn't try.

The **primary threat is an honest agent steered by Indirect Prompt Injection (IPI)**: text
the agent reads from an untrusted repo, file, web page, issue or tool result tells it to
do something the user didn't ask for (run a command, plant a git hook, send a secret
somewhere). The agent still follows the protocol and still asks permission where its own
policy says to. honk's job here is to make every approval informed, avoid approvals that
outlive what the user meant, and stay off paths that would let an injection run code
later without a prompt. For this topology everything below is **defence in depth**.

#### Containerized or remote agent (`docker run -i … goose acp`, `ssh host goose acp`)

The agent can only reach the user's machine through honk. The Client RPCs (`fs/*`,
`terminal/*`) are then the **formal host privilege boundary**, and honk treats them as one
even against an agent that ignores the protocol (ADR-0001): every check below is enforced
in the handler, not left to the agent. The agent's own tools act inside the container or
on the remote host, not on the user's machine.

The tightest setting removes the boundary altogether. With it, the agent can read nothing
on the host through honk, write nothing and run nothing:

```toml
# <user config dir>/honk/config.toml (`honk doctor` shows it; `honk init-config` writes one)
[agent]
command = ["docker", "run", "--rm", "-i", "my-goose-image", "goose", "acp"]

[client]
fs = "off"           # or "read-only" if the agent should read workspace files
terminal = false     # no terminal/* at all

[fs]
allow_outside_workspace = false   # the default; keep it

[permissions]
auto_approve = ["read", "search", "think"]   # the default; never add "execute" or "fetch"
```

`fs = "read-only"` is the usual middle ground: the agent reads workspace files (under the
Active-Turn gate and workspace confinement) and can neither write nor execute. Container
hygiene is the user's job, not honk's: don't mount the home directory, the Docker socket
or credential directories into the agent's container, and block the cloud metadata
address from it if it runs on a cloud VM (see "Network" below).

### Trust boundaries

```text
 untrusted content ──(IPI)──► agent ──ACP over stdio──► honk ──► user's files, commands
 (repo files, web, MCP)        │                         ▲  │
                               │ own tools (local only)  │  └─ permission dialog ◄── user
                               └─► files, shell, network │
                                   (not seen by honk)    └── editor state, git status
```

- **Agent → honk (Client RPCs):** enforced by honk. Untrusted in both topologies.
- **Agent → `session/request_permission`:** the agent *chooses* to ask, and the request is
  agent-authored. honk shows its full input but can't make the agent ask.
- **Agent's own tools and network:** outside honk entirely. honk sees only what the agent
  reports in `tool_call` notifications.
- **User → honk:** trusted. `--yolo` and `/yolo` are the user's explicit choice to drop
  most prompts (Protected Paths still hold).

### Controls and their limits

| Control | What it covers | Limits | Status |
|---|---|---|---|
| Full permission dialog (VULN-08) | The dialog shows the complete `raw_input`, scrollable, above the agent's title, with an "N more lines" marker, so a long command can't hide its tail. | It shows what the agent sends; if the agent's description and its real action differ, only the raw input is trustworthy. | Done (#6) |
| Capability toggles | `[client] fs` / `terminal` decide what honk offers at `initialize`, and the handlers reject the rest with `method_not_found`. | Client RPCs only. | Done (#8) |
| Active-Turn gate | `fs/read_text_file`, `fs/write_text_file` and `terminal/create` are refused when no Turn is active, so the agent can't act while the user isn't driving it. | Terminals created during a Turn keep running after it ends until released or killed. | Done (#11) |
| Prior Approval exact matching | A write or new terminal is let through without a second prompt only if it matches, exactly, a tool call the user approved in this Turn: `(resolved path, new text)` or `(command, args, resolved cwd, env)`. Single-use; ends with the Turn. Anything else gets honk's own prompt with a diff against disk, or the full command, args, cwd and env. | Matches the effect, not intent: if the user approves a harmful call, its matching RPC goes through. Policy (`auto_approve`, Standing Grant, `--yolo`) can also authorize it without a prompt. | Done (#11) |
| Standing Grants | "Always" becomes a grant honk holds, keyed on `(kind, name)` only, directory-scoped for file tools, Turn-scoped for `execute`, listed and revoked with `/permissions`, shown in the status bar. The agent only ever gets `allow_once`, so it stores no rules of its own. | A grant covers every later call to that tool within its scope, including injected ones. Tools without a `name` get no "Always". | Done (#10, ADR-0002) |
| Background `git` polling flags | Every git call honk makes runs with `-c core.fsmonitor=false --no-optional-locks` and `GIT_OPTIONAL_LOCKS=0`, so polling an untrusted checkout can't run a repo-configured fsmonitor hook or take locks. | Covers honk's own git calls only, not git run by the agent or the user. | Done (#7) |
| Protected Paths | Git `hooks`/`config`/`info` in any `.git` (including a worktree's or submodule's common dir), `.gitmodules`, honk's config, VS Code `User/` settings. `fs/write_text_file` refuses them, and a mutating Permission request naming one is answered "no" without a prompt, even under `--yolo`. Paths are checked as given and with symlinks resolved, case-folded on macOS and Windows. | Client RPCs and the paths an agent declares in Permission requests. The agent's own file tools can still write them if it doesn't ask, or names a different path. | Done (#13) |
| Sensitive Paths | `.vscode/`, `.idea/`, `.venv/`, `.env*`, `.envrc` always need a one-off Allow once / Deny; `auto_approve` and Standing Grants don't apply. | Same reach as Protected Paths. `--yolo` skips the prompt. The dialog doesn't yet say *why* the path is Sensitive. | Done (#13) |
| Workspace confinement for `fs/*` | Client file RPCs need absolute paths that resolve inside the workspace, unless `[fs] allow_outside_workspace`. | Client RPCs only. | Done |
| `fetch` not auto-approved (VULN-05) | `fetch` was removed from the default `auto_approve`, so outbound requests prompt by default. | See "Network" below: honk only sees fetches the agent reports and asks about. | Done (#7) |
| Direct `exec` and Dangerous Variables (VULN-02) | `terminal/create` never uses a shell: it execs `command` + `args`. A whole line sent without `args` is split into words (`shlex` on POSIX, whitespace on Windows) and the dialog shows the argv that will run; a line using shell syntax (pipes, `;`/`&&`, redirections, `$`/backtick, globs, `~`, a leading `NAME=value`; on Windows also cmd.exe and PowerShell syntax) is refused with `invalid_params`. Setting a Dangerous Variable (loader, shell-startup, interpreter or git exec variables, or a `PATH` different from honk's) forces a one-off Allow once / Deny naming it, for `terminal/create` and for Permission requests that carry an env; `auto_approve`, Standing Grants and Prior Approvals don't apply. | The denylist is best-effort: programs read many variables. Only `--yolo` skips the confirmation. The program is looked up on honk's own `PATH`; on Windows a `.bat`/`.cmd` still runs through `cmd.exe`. Terminals inherit honk's whole environment. An agent can still ask openly for `sh -c '…'`, which the dialog shows as such. | Done (#12) |
| Workspace-confined `@mention` embedding (VULN-06) | An `@mention` is embedded automatically only if it is inside the workspace both as typed and with symlinks resolved, and isn't a Credential Path (`.ssh/`, `.aws/`, `.gnupg/`, `.kube/`, `.netrc`, `*.pem`, `*.key`, …), Sensitive Path or Protected Path. Anything else is a Flagged mention: previewed with `⚠` as the user types, then Embed / Link only (`resource_link`, file not read) / Cancel on submit, with Cancel focused. | `--yolo` embeds without asking. A file swapped between submit and send isn't re-checked. Link only still tells the agent the path, and its own tools can read it. The active editor file is always sent as a link and never flagged. | Done (#14) |
| 1 MB resource caps (VULN-07) | `fs/read_text_file` `stat`s the path first: a directory, FIFO, socket or device is refused (`invalid_params`) without being opened, so a FIFO can't hang honk. It streams the `line`/`limit` range in bounded pieces and returns at most 1,000,000 UTF-8 bytes; a bigger slice, including a whole-file read of a file over 1 MB, is refused with a hint naming a `line`/`limit` that fits. `terminal/create` clamps `output_byte_limit` to 1,000,000 bytes (missing or non-positive means 1,000,000). | A single line over 1 MB can't be read at all, since there's no way to page within a line. Client RPCs only: the agent's own tools read files and buffer output without these caps. | Done (#9) |
| Editor-context escaping (VULN-09) | Every value honk interpolates into the `<editor-context>` block (file paths and the `source` attribute) has control characters removed (C0 including `\r`/`\n`, DEL, C1, U+2028/9) and `< > & " '` HTML-escaped, so a crafted filename can't close the block or forge a line of context. The same helper is meant for any future framed context (e.g. a `/compact` summary, #37). | Only honk's framing is protected: file *contents* the agent reads are still untrusted text and can carry prompt injection. | Done (#9) |

### Network: exfiltration and cloud metadata

Network access is the main way an injected instruction turns into data loss: read a secret,
then send it out. honk's controls bound this only partly.

- **`fetch` is a prompt, not a block.** Since #7 it isn't auto-approved, but a user who
  approves it (or grants it with "Always") lets the agent request any URL, including:
  - cloud instance metadata: `169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`,
    which hand out short-lived cloud credentials to anything on the VM;
  - other link-local (`169.254.0.0/16`, `fe80::/10`) and loopback addresses, including
    honk's own rate-limit proxy and other local services;
  - internal hosts reachable from the user's network (RFC 1918 ranges, intranet names).

  Read the URL in the dialog before approving, and be wary of a Standing Grant on `fetch`.
  Data can also leave in the *query string* of an innocent-looking URL.
- **honk has no visibility into sockets the agent process opens itself.** A local agent's
  shell tool, an MCP server or the agent's own HTTP client can make requests honk never
  hears about. Only reported tool calls and Permission requests are visible. Restricting
  the agent's network (container network policy, a firewall rule, an egress proxy) is
  the only real control; honk can't provide it.
- **Commands are network access too.** An approved `curl`, `git push` or `pip install` from
  a terminal reaches the network as freely as `fetch`.
- **On cloud VMs and CI runners**, block the metadata address for the agent (e.g. IMDSv2
  with a hop limit of 1 and a container network that can't route to `169.254.169.254`),
  or run it where there are no instance credentials to steal.

### Not covered

- A **malicious local agent**: it already has the user's privileges.
- The **agent's own tools** that don't go through a Permission request, and anything a
  Permission request leaves out or misdescribes.
- **Approvals the user gives** to a harmful call, and anything under `--yolo`, apart from
  Protected Paths.
- **The LLM provider and the agent's MCP servers**: what they see, store or send.
- **A compromised honk config or Python environment**: honk trusts its own install.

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
`run_test()` bypasses Textual's terminal driver, so `tests/test_terminal_input.py` runs the real
`honk` on a PTY instead and writes raw bytes to it (POSIX only).
Proxy tests run the real server against a scripted fake gateway on loopback
(`tests/test_proxy_server.py`); limiter tests use a fake clock, so nothing actually waits.
