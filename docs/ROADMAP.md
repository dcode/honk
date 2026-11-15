# Roadmap / working notes

> **Coming back after a break?** Read "Where I left off" first, then run
> `uv sync && uv run pytest` to confirm the tree is green.

## Where I left off

- _2026-11-15_ — Initial MVP. All checks green (ruff, strict pyright, 99 tests, ~92% coverage).
  **Not yet run against a real `goose acp`** — the sandbox it was built in could not download
  the goose binary. Every protocol path is exercised against `tests/fake_agent.py` instead.
- Code lives at https://github.com/dcode/honk (`main`).
- **Next step:** install goose on a real machine, run `honk doctor`, then `honk`, and work
  through the "Validate against real Goose" checklist below. Expect small schema/behaviour
  surprises (e.g. which session updates goose actually sends, how it renders `resource_link`).

## Validate against real Goose (do this first)

- [ ] `honk doctor` resolves goose; `honk` connects and shows agent name/version
- [ ] Basic chat streams correctly; markdown renders
- [ ] Tool calls: titles/kinds/diffs look sensible for goose's developer extension
- [ ] Permission prompts appear (try `GOOSE_MODE=approve`) and Allow/Deny/Always work
- [ ] Does goose expose modes (`/mode`) and/or a model config option (`/model`)?
- [ ] Does goose use client `fs/*` / `terminal/*`, or only its own tools?
- [ ] Esc cancels a long turn cleanly
- [ ] `/load <id>` with a real goose session id (does goose advertise `loadSession`?)
- [ ] Editor context: does goose make use of the `<editor-context>` block and the resource link?
- [ ] Windows: PowerShell + Windows Terminal, and VS Code integrated terminal
- [ ] macOS: Terminal.app / iTerm2 / VS Code
- [ ] SSH: plain SSH session, and VS Code Remote-SSH integrated terminal (`/open` should work)

## Done (MVP)

- [x] uv + hatch project, ruff, strict pyright, pytest (+asyncio, +cov), CI matrix (3 OS × 3.13/3.14)
- [x] ACP client over stdio via the official SDK: initialize, session/new, prompt, cancel,
      set_mode, set_config_option, load_session
- [x] Client methods: `fs/read_text_file`, `fs/write_text_file` (workspace-sandboxed),
      `terminal/*` (create/output/wait/kill/release, byte-limited output)
- [x] Permission prompts (modal) + auto-approve by tool kind + "always" memory + yolo
- [x] Transcript: streaming markdown, collapsible thoughts, tool calls updated in place with
      diffs, plan checklist, notices, usage in status bar
- [x] Ordered session-update processing (see ARCHITECTURE.md)
- [x] Terminal/host detection: VS Code, Cursor, Windsurf, JetBrains, Windows Terminal, iTerm,
      Apple Terminal, WezTerm, Ghostty, kitty, tmux; SSH / WSL / container flags
- [x] VS Code editor state from `state.vscdb` (open tabs, active file, MRU order)
- [x] git-modified files as universal fallback context
- [x] `@path` mentions → embedded resources / resource links
- [x] Slash commands, prompt history, inline mode, `honk doctor`, `honk init-config`

## Next up

- [ ] **Autocomplete** in the prompt for `/commands` and `@paths` (Textual suggester or popup)
- [ ] **Auth**: handle `auth_methods` / `auth_required` on `session/new` (call `authenticate`)
- [ ] **Session picker**: `session/list` (if supported) for `/load` without knowing the id
- [ ] **Live terminal output** inside tool-call widgets (poll `TerminalManager` for embedded
      `terminal` content instead of just showing the id)
- [ ] **Diff review for client writes**: optionally show a diff + confirm before
      `fs/write_text_file` writes
- [ ] **Persist "allow always"** decisions per workspace (opt-in)
- [ ] **Transcript export** (`/save` to markdown)
- [ ] Image paste / `@image.png` as `ImageContentBlock` when the agent supports images

## Editor integration ideas (no extension required)

- [ ] Watch `state.vscdb` mtime and refresh context immediately instead of polling every 5s
- [ ] Remote-SSH: read the *client's* editor state is impossible from the remote; consider an
      opt-in helper that forwards it, or rely on the `code` CLI + git (current behaviour)
- [ ] Selection/cursor: VS Code doesn't persist it in a readable way; would need an extension
      → see "optional companion extension" below
- [ ] ACP unstable `document/didOpen|didFocus` notifications: send editor context natively
      once goose supports them (needs `use_unstable_protocol=True`)
- [ ] JetBrains: read `.idea/workspace.xml` for open files (same best-effort approach)

## Later / maybe

- [ ] Optional tiny VS Code companion extension (selection, diagnostics, live active file)
      — only if the extension-free approach proves too limiting
- [ ] Multiple agents / switch agent at runtime
- [ ] MCP server passthrough in `session/new` from honk config
- [ ] Themes beyond Textual built-ins
- [ ] PyInstaller/zipapp single-file build for locked-down machines

## Known issues / caveats

- VS Code writes editor state lazily, so the active file can lag.
- Under VS Code Remote-SSH, open-editor detection is unavailable (state lives on the client).
- Ctrl+C is bound to cancel/quit, so it no longer copies a TextArea selection (use the
  terminal's own copy, or Ctrl+Shift+C in most terminals).
