# honk 🪿

A cross-platform terminal UI for [Goose](https://block.github.io/goose/) — or any agent that
speaks the [Agent Client Protocol](https://agentclientprotocol.com) (ACP) — written in pure
Python. No Node.js required.

![screenshot](docs/screenshot.svg)

- **Works anywhere a terminal does**: Windows, macOS, Linux, over SSH, in tmux, inside WSL.
- **Notices VS Code (and Cursor/Windsurf)** when launched from an integrated terminal: shows and
  attaches the active editor file, can open files in the editor window (`/open`, even over
  Remote-SSH), and falls back to git context everywhere else. No editor extension needed.
- **Full ACP client**: streaming markdown, thoughts, tool calls with diffs, plans, permission
  prompts, session modes, config options (model selection), session load, and the client-side
  `fs/*` and `terminal/*` methods.
- **Inline mode** (`--inline`) keeps your shell scrollback, Claude-Code style.

## Install

```bash
uv tool install git+<this repo>      # or, from a checkout:
uv tool install .
```

You also need an ACP agent on `PATH`. For Goose that's the `goose` CLI (configure a provider
once with `goose configure`); honk runs `goose acp` by default.

## Use

```bash
honk                     # full-screen, in the current directory
honk --inline            # render below the prompt, keep scrollback
honk -C ~/src/project    # different workspace
honk --continue          # resume this workspace's newest session
honk --resume            # pick a past session (or: honk --resume <id>)
honk --resume --provider openai --model gpt-oss-120b   # resume on another provider/model
honk --agent "goose acp --with-builtin developer"
honk doctor              # what did honk detect? (terminal, editor, agent path, context)
honk init-config         # write a commented example config
honk proxy serve         # local rate-limit proxy for your LLM gateway (see below)
```

| Key | Action |
|---|---|
| `Enter` | send |
| `Shift+Enter` / `Alt+Enter` / `Ctrl+J` | newline (Shift+Enter needs a terminal that reports it, e.g. kitty, WezTerm, Ghostty, iTerm2 with CSI u) |
| `Ctrl+O` | switch model (keeps what you've typed); also "Switch model" in the `Ctrl+P` palette |
| `Ctrl+D` | quit, on an empty prompt (asks first; tick "Don't ask again" or set `[ui] confirm_quit = false`) |
| `↑` / `↓` (on first/last line) | prompt history |
| `Esc` | cancel the running turn |
| `Ctrl+C` | cancel turn; twice to quit |
| `Ctrl+L` | clear transcript |
| `Ctrl+T` | show/hide thoughts |
| `1`…`n`, `Esc` | answer a permission prompt |

Type `@path` (or `@"path with spaces"`) to attach files or directories. The context bar shows
what will be attached as you type: `📎 @path` for an ordinary workspace file, which is embedded
(up to 256 KB) when the agent supports it, and `⚠ @path (reason)` for anything outside the
workspace or on a sensitive path (`.env*`, `.envrc`, `.vscode/`, `.git/config`, `~/.ssh`,
`~/.aws`, `~/.gnupg`, `~/.kube`, `~/.config/gcloud`, `~/.docker/config.json`, `.netrc`,
`.npmrc`, `.pypirc`, `.git-credentials`, `*.pem`, `*.key`, `*.p12`, `*.pfx`). Sending a `⚠`
mention asks first: **Embed** the file, **Link only** (a `resource_link`, the file isn't
read), or **Cancel** (the prompt goes back into the input). `--yolo` embeds without asking.

**Copy:** selecting text with the mouse copies it, in the transcript, dialogs or the prompt
(double-click selects a block). honk asks the terminal to set the clipboard (OSC 52), which works
over SSH and in VS Code's terminal, and locally also runs `pbcopy`, `clip.exe`, `wl-copy`, `xclip`
or `xsel`. In tmux it uses `tmux load-buffer -w` (tmux 3.2+). Over SSH the terminal must allow
OSC 52: iTerm2 needs "Applications in terminal may access clipboard", and Apple Terminal doesn't
support it: there, hold `Fn` while dragging (or turn off View → Allow Mouse Reporting) to select
with the terminal itself, then `Cmd+C`.

**Paste:** more than 2 lines (or 800 characters) shows as `[Pasted Text #1, 12 Lines]`; the agent
gets the full text. The placeholder deletes as a unit. `@path` mentions inside a paste attach as
if typed, and show in the context bar.

**Tab name:** honk shows as `🪿 honk` in terminal tabs. VS Code names tabs after the process, which
on macOS is always `python`; there, set `"terminal.integrated.tabs.title": "${sequence}"`.

Slash commands:
`/help /new /clear /mode /model /provider /config /context /open /load /yolo /permissions /app /proxy`
`/log /quit`.
Commands the agent advertises (e.g. Goose's own) show up in `/help` and are passed through.

Resuming: the agent keeps each session's history, and honk lists this workspace's sessions with
`session/list` and brings one back with `session/load`, which replays it into the transcript.
`/load` with no id (or `honk --resume`) opens a filterable picker showing each session's title or
last message, age, size and model; Esc keeps the current session. A resumed session comes back on
the provider and model it last used; `--model`/`--provider` then switch it, checked against the
agent's choices. Nothing approved in the earlier session carries over: Standing Grants start
empty in every new or resumed session.

Switching model and provider: a bare `/model` (or `Ctrl+O`) opens a filterable picker showing
the current provider and model; its first entry changes provider, then lists that provider's
models. `/model <model>`, `/model --provider <provider> [model]` and `/provider <provider>` do
the same from the prompt. The switch is in place: the conversation carries on in the same
session (Goose 1.61.1 switches through its `provider` config option and doesn't change its own
default). A provider without credentials reports Goose's reason, e.g. a missing API key.

Values are checked against the choices the agent advertises before they're sent
(case-insensitive, by value or display name), with near matches suggested for a typo; any other
flag is refused, never sent. `--custom` sends a model the agent doesn't list. `/config <id>
<value>` works the same way for any config option.

## Rate-limit proxy

If your LLM gateway enforces per-key quotas, `honk proxy` keeps every client under them.
It handles requests and tokens per minute, concurrent requests, and a rolling-24h credit
budget weighted per model. Under a burst limit it makes requests wait; it fails fast when
the daily budget is spent. Models stay selectable as usual. Design: ADR-0003.

```toml
[proxy]
enabled = true                      # honk points goose at the proxy, shows credits in the status bar
upstream = "https://gateway.example"
[proxy.limits]
tier = "tier1"                      # or "custom" with daily_credits / tpm / rpm / concurrency
```

```bash
honk proxy serve -v               # foreground, logs each request's tokens and credits
honk proxy install-launchd        # macOS: run at login, so goose outside honk can share it
honk proxy status                 # usage vs limits, model weights
```

Point other goose instances at it with `OPENAI_HOST=http://127.0.0.1:8787`. In honk,
`/proxy` shows the same table, and `Ctrl+O` lists each model's credit weights.

## Configuration

`honk init-config` writes `config.toml` to your platform config dir
(`~/.config/honk/` on Linux, `~/Library/Application Support/honk/` on macOS,
`%APPDATA%\honk\` on Windows). Override the location with `HONK_CONFIG` or `--config`.
See [`honk/config.py`](src/honk/config.py) for every option; highlights:

```toml
[agent]
command = ["goose", "acp"]
env = { GOOSE_PROVIDER = "openai" }

[permissions]
auto_approve = ["read", "search", "think"]   # tool kinds that never prompt

[ide]
mode = "auto"              # auto | vscode | off
attach_active_editor = true
# storage_dir = "..."      # VS Code workspaceStorage override (Insiders, portable installs)
```

## How the VS Code integration works (and its limits)

No extension is involved, so honk only uses what VS Code already exposes:

| Signal | Source | Works over Remote-SSH? |
|---|---|---|
| "I'm in a VS Code terminal" | `TERM_PROGRAM=vscode`, `VSCODE_IPC_HOOK_CLI`, … | yes |
| Open files / active file | `workspaceStorage/<hash>/state.vscdb` (SQLite, read-only) | **no** — state lives on the client |
| Open a file in the editor | the `code` CLI VS Code puts on `PATH` | yes |
| Modified files | `git status` | yes |

VS Code writes its editor state lazily (on idle/blur/close), so the "active file" can lag by
seconds. `/context` shows exactly what was detected and when it was last written.

## Development

```bash
uv sync
uv run pytest                   # includes end-to-end tests against tests/fake_agent.py
uv run ruff format && uv run ruff check && uv run pyright
uv run honk --agent "python tests/fake_agent.py"   # try the UI without goose
```

Where things are and what's next: [`docs/ROADMAP.md`](docs/ROADMAP.md) and
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
