# Roadmap / working notes

> **Coming back after a break?** Read "Where I left off" first, then run
> `uv sync && uv run pytest` to confirm the tree is green.

## Where I left off

- _2027-01-01_ — #52 on `claude/gifted-hamilton-l40bnk`: running out of daily credits is now an
  error instead of an endless spinner. Goose sleeps for a 429's `Retry-After` (capped at 1 h, three
  times) and only says so in its log. Two fixes: the proxy no longer sends `Retry-After` on credit
  429s (ADR-0003, amended), and without the proxy honk follows goose's log
  (`agent/goose_log.py`) and cancels the Turn when goose would wait more than 2 minutes.
  The proxy also recognises the gateway's "Daily credit limit exceeded" by its message.
  Checked with the real goose 1.61.1 binary against a fake gateway: error after 1 s directly and
  7 s through the proxy, where v0.2.2 kept waiting. **After upgrading, restart a running
  `honk proxy serve`** (or its launchd agent). Not yet tried against the real gateway.
  Not done: goose still waits silently, without the proxy, when honk can't read its log: in a
  container, on another host, or with `RUST_LOG=warn` or less. A "no response for N minutes" hint
  in the spinner would cover those.
- _2026-12-30_ — Fixed the crash on mouse input after VS Code reconnects its window (VPN drop,
  laptop sleep) in dcode/honk#53, tagged `v0.2.2`. VS Code restores the screen without
  the SGR mouse encoding, so clicks past column 95 arrive as bytes that aren't UTF-8 and
  Textual's input thread died. `tui/terminal_input.py` now tolerates them and asks for SGR
  again; see "The terminal can forget honk's mouse mode" in ARCHITECTURE.md, including when it
  can be removed. Tested on a real PTY and against VS Code's xterm.js serializer, and confirmed by
  hand with a real VS Code reconnect on macOS. Windows reads input differently and isn't covered.
- _2026-12-28_ — Fixed the crash at the end of every turn with ACP SDK 1.2.0 (released
  2026-12-27) in dcode/honk#49, tagged `v0.2.1`. The SDK dropped the unstable
  `PromptResponse.usage`, which `run_prompt` read. `uv tool install` ignores `uv.lock`, so
  installs got 1.2.0 while CI stayed green on 1.0.0. The read is gone: `ctx used/size` comes
  from `usage_update` alone (Goose 1.61.1 sends the same number there). The lock is now on
  1.2.0, and tool calls render its new `session` content, which would also have crashed.
  Confirmed by hand that it fixes the crash.
  To catch the next one before users do, `.github/workflows/latest-deps.yml` (dcode/honk#50)
  runs the tests and pyright daily against the newest runtime dependencies, as
  `uv tool install` would pick them. If it goes red, a dependency changed, not honk: the
  upgrade step's log lists what moved.
- _2026-12-22_ — Copy on select and paste placeholders on `claude/trusting-lovelace-c6vy8f`.
  `honk/clipboard.py` adds local and tmux helpers next to Textual's OSC 52;
  `tui/pastes.py` holds the text behind `[Pasted Text #1, N Lines]`, and `PromptInput.edit`
  keeps a placeholder atomic. Tool output is now `Text`, because Textual can't select inside a
  Rich `Group`/`Syntax`. Checked end to end in local tmux with the fake agent, and
  by hand over SSH in VS Code's terminal (Remote-SSH) and iTerm2. Apple Terminal over SSH can't
  work (no OSC 52; workaround in the README) but works locally via `pbcopy`. Not yet tried: the
  Windows/WSL and Linux desktop helpers.
  Also: `honk/title.py` names the process and terminal title `🪿 honk` (new dependency
  `setproctitle`), so VS Code tabs don't say `python`. Not yet seen in a real VS Code tab.
- _2026-12-13_ — #33 on `feat/33-session-resume` (draft PR). `honk --continue`,
  `honk -r/--resume [id]` (bare: picker), `--model`/`--provider` on start, and a bare `/load`
  picker, all via the agent's `session/list` + `session/load`. Fixed in passing: session-scoped
  Standing Grants used to survive `/new` and `/load`. Not yet tried against real goose:
  `honk --continue` in a workspace with goose history, and a `--provider` switch on resume.
  Not done: a context-size warning on resume (Goose doesn't advertise model context limits over
  ACP).
- _2026-12-13_ — #32 on `feat/32-provider-picker` (draft PR). Bare `/model` and `Ctrl+O` open
  the picker with a "⇄ Provider: …" entry; `/provider [name]` and `/model --provider p [m]`
  switch in place via `AgentSession.switch_provider` (Goose's `provider` config option). #33
  should call `switch_provider`/`choose` after `session/load`. Not yet tried against real
  goose: switch google → `custom_gvirt` and check the next prompt goes there.
- _2026-12-12_ — #31 on `fix/31-model-args` (draft PR). `/model` and `/config` check values
  against the advertised choices (`agent/options.py`, shared with the picker and #33's
  `--resume --model`); flags are refused with usage, never sent. Goose 1.61.1 (read from source)
  advertises a `provider` config option and switches provider in-process per session, keeping
  the conversation and not touching `active_provider`; #32's picker should use it, keeping
  restart-and-`session/load` for agents without one.
- _2026-12-12_ — #9 (VULN-07, VULN-09) on `feat/9-caps-escaping` (draft PR).
  `fs/read_text_file` reads regular files only (a directory, FIFO, socket or device is
  `invalid_params`, checked with `stat` before any open) and streams the `line`/`limit` range
  (`agent/files.py`). A response is capped at 1,000,000 UTF-8 bytes; a bigger slice gets
  `invalid_params` with a `line`/`limit` hint. `terminal/create` clamps `output_byte_limit` to
  1,000,000. `<editor-context>` values go through `agent/framing.py::escape_framed` (control
  characters stripped, `< > & " '` escaped); reuse it for #37's `/compact` framing. Follow-up:
  update the VULN-07/VULN-09 threat-model rows on dcode/honk#30.
- _2026-12-12_ — #14 (VULN-06) on `feat/14-mention-confinement` (draft PR). `@mentions` embed
  automatically only for non-sensitive files inside the workspace (symlinks resolved).
  Anything else is a Flagged mention: `⚠` in the live context-bar preview and an
  Embed / Link only / Cancel modal on submit (`--yolo` embeds). Credential patterns live in
  `agent/paths.py` next to the Sensitive/Protected Path rules. The threat-model table on
  dcode/honk#30 needs a VULN-06 row update once both land.
- _2026-12-12_ — #12 (VULN-02) on `feat/12-direct-exec-env` (draft PR). `terminal/create`
  always uses `create_subprocess_exec`. A whole command line with no `args` is split into
  words (`shlex` on POSIX, whitespace on Windows) and the dialog shows the resulting argv; a
  line using shell syntax (pipes, `;`, redirections, `$`, globs, ...) is refused with
  `invalid_params` so the agent resends it as `command` + `args` (or an explicit `sh -c`).
  Dangerous Variables (`agent/envvars.py`, a best-effort denylist plus any `PATH` change)
  force an Allow once / Deny naming them, on both `terminal/create` and
  `session/request_permission`; only `--yolo` skips it. Follow-up: update the threat-model
  table on dcode/honk#30. Not yet tried against real goose: check that it sends `args`.
- _2026-12-12_ — #15 threat model: "Threat model" section in `docs/ARCHITECTURE.md` (both
  topologies, trust boundaries, a controls table with each control's limits and status,
  `fetch`/cloud metadata exfiltration, hardened container config) on `docs/15-threat-model`
  (dcode/honk#30). All #1 controls are now Done (#12, #14 and #9 merged), so every row is
  Done; future security changes should keep the table in step.
- _2026-11-30_ — #24 rate-limit proxy implemented on `feat/24-rate-limit-proxy` (PR open).
  Usage:
  - `honk proxy serve` (or `install-launchd` on macOS) with `[proxy] upstream` set.
  - `[proxy] enabled = true` makes honk point goose at it (`OPENAI_HOST`) and show
    credits in the status bar.
  - Inspect it with `/proxy` or `honk proxy status`.
  - Design is in ADR-0003.

  **Not yet tried against the real gateway.** Check:
  1. `/v1/models` is fetched with the client key and weights show in `Ctrl+O`.
  2. Streamed responses carry `usage` (otherwise usage is estimated: see "(estimated)" in
     `honk proxy serve -v`).
  3. Real 429 bodies classify correctly: credit 429s fail fast, concurrency 429s retry.
     (The credit message in #52 does; its `type`/`code` are still unknown.)
  4. Goose actually honours `OPENAI_HOST` for the configured provider (1.61.1 does for
     `openai`). If it uses another provider, set `agent_host_env`.

- _2026-11-30_ — Security chain (#8, #6, #10, #11) merged. #25: `Ctrl+O`/palette model picker
  that keeps the typed prompt, Shift+Enter newline, Ctrl+D quit with "Don't ask again"
  (stored in `$HONK_STATE_DIR`/platform state dir, `honk/prefs.py`). Next: #24, the local
  rate-limit proxy (RPM, TPM, concurrency, rolling-24h credits; weights from `/v1/models`).
- _2026-11-29_ — Security chain for #11 done as stacked PRs, all awaiting review/merge:
  #8 `[client]` capability toggles (dcode/honk#20) → #6 un-truncated permission dialog
  (dcode/honk#21) → #10 Standing Grants + `/permissions` (dcode/honk#22, based on #21) →
  #11 Active-Turn gate + Prior Approvals + local confirmation (based on #22 with #8 merged
  in). Merge in that order. Added `docs/adr/` (ADR-0001, ADR-0002) and `GLOSSARY.md`.
  **Behaviour change to remember:** client writes/terminals now prompt unless approved
  (exact Prior Approval, `auto_approve`, Standing Grant or `--yolo`); "Always" no longer
  reaches the agent. Next: #12 (env vars, shell fallback) and #13 (protected paths) build
  on #11's local confirmation; then #18 (MCP Apps bridge) is unblocked.
- _2026-12-12_ — #13 Protected Path hard blocks and Sensitive Path confirmations
  (`agent/paths.py`): `fs/write_text_file` and `session/request_permission` both classify the
  paths involved (symlinks resolved, case-folded on macOS/Windows, git worktree/submodule
  common dir). Protected → `invalid_params` / auto-reject even under `--yolo`; Sensitive →
  one-off Allow once / Deny that `auto_approve` and Standing Grants can't skip. Not covered:
  an agent's own file tools (ADR-0001), and the confirmation dialog doesn't yet say _why_ a
  path is Sensitive.
- _2026-11-29_ — MCP Apps (tracking #16). Phase 1 (#17) merged in dcode/honk#19:
  honk detects Goose's `tool_call_update._meta.goose.mcpApp`, marks the tool call
  "🧩 interactive app available", and adds `/app` (list; opening explains it isn't supported yet)
  plus an app count in `/context`. The metadata location comes from Goose's source (`c546eaa`);
  still spot-check it against a real `goose acp`. Phase 2 (#18, browser bridge) is blocked by #11.
- _2026-11-19_ — Fixed UI freezes. Slash commands (`/new`, `/model`, `/load`…) awaited the
  agent inside the input handler, blocking keystrokes for as long as the agent took (~2 s in
  tests; seconds with goose's `session/new`). They now run in a serialized worker. Streaming
  is coalesced via `MarkdownStream`: a 2,000-chunk reply now finishes rendering in ~0.7 s
  instead of ~13 s. Regression tests in `tests/test_app.py`. Still worth confirming against
  real goose over SSH, where repaint costs are higher.
- _2026-11-15_ — Adversarial security review completed (Issue #1). Reached final consensus
  on a 4-tier security hardening plan addressing prompt injection, client endpoint gates,
  dangerous environment variables, and git metadata protection.
- _2026-11-15_ — Initial MVP. All checks green (ruff, strict pyright, 99 tests, ~92% coverage).
  **Not yet run against a real `goose acp`** — every protocol path is exercised against
  `tests/fake_agent.py`.
- Code lives at <https://github.com/dcode/honk> (`main`).
- _2026-11-16_ — Planned **steer** (send a message into a running goose turn); design notes
  under "Next up → Steer". Reference demo: `docs/reference/acp_steer.py`.
- **Next step:** finish Tier 2/3 (#12, #14, #9), then validate against real Goose.

## Security Hardening (from Issue #1)

```mermaid
flowchart TD
    subgraph T1["Tier 1: Immediate Safety & Hardening"]
        A1["VULN-08: Full scrollable raw_input in dialog"]
        A2["VULN-03a: git -c core.fsmonitor=false --no-optional-locks"]
        A3["VULN-05: Remove fetch from default auto_approve"]
    end

    subgraph T2["Tier 2: Core Boundaries & Enforcements"]
        B1["Capability toggles ([client] fs, terminal)"]
        B2["VULN-01: Exact-match confirmation on fs/write & terminal/create"]
        B3["VULN-02: Drop shell fallback + dangerous-env confirmation"]
        B4["VULN-03b: Hard block .git/hooks, config, modules & config dirs"]
        B5["VULN-04: kind+name keying, turn-scoped execute, /permissions"]
    end

    subgraph T3["Tier 3: Sanitization & Robustness"]
        C1["VULN-06: Confine @mention embedding to workspace"]
        C2["VULN-07: Streamed file reads + 1MB terminal clamp"]
        C3["VULN-09: Sanitize context delimiters"]
    end

    subgraph T4["Tier 4: Documentation"]
        D1["Threat model section in docs/ARCHITECTURE.md"]
        D2["Track all items in docs/ROADMAP.md"]
    end

    T1 --> T2 --> T3 --> T4
```

### Tier 1: Immediate Safety & Hardening

- [x] **VULN-08** (#6): Full, scrollable `raw_input` in permission dialog, displayed above agent
      title with "N more lines" indicator
- [x] **VULN-03a** (#7): Add `-c core.fsmonitor=false --no-optional-locks` and
      `GIT_OPTIONAL_LOCKS=0` to all honk-initiated git calls
- [x] **VULN-05** (#7): Remove `fetch` from default `auto_approve` list in config and example
      template

### Tier 2: Core Boundaries & Enforcements

- [x] **Capability toggles** (#8): Add `[client] fs = "read-write" | "read-only" | "off"` and
      `terminal = true | false`; reject disabled capabilities with `method_not_found`
- [x] **VULN-01** (#11): Honk-side confirmation for `fs/write_text_file` and `terminal/create`; skip
      only on exact match with user-approved tool call; reject when no turn is active
- [x] **VULN-02** (#12): Drop `create_subprocess_shell` fallback in `TerminalManager`; force named
      confirmation on dangerous loader/interpreter env vars (`LD_*`, `DYLD_*`, `PYTHON*`,
      `NODE_OPTIONS`, `BASH_ENV`, `PATH`, etc.) unless `--yolo`
- [x] **VULN-03b** (#13): Hard block writes to `**/.git/{hooks,config,info}/**`, `.gitmodules`, honk
      config dir, and VS Code user settings dir (resolved, case-insensitive, worktree-aware);
      confirmation prompt for `.vscode/`, `.idea/`, `.venv/`, `.env*`, `.envrc`
- [x] **VULN-04** (#10): Key permission cache on `kind + name` only; warn on broad `execute` tools;
      directory-scoped grants when locations provided; `execute` grants expire at turn end; show
      standing grants in status bar; add `/permissions` command

### Tier 3: Sanitization & Robustness

- [x] **VULN-06** (#14): Restrict `@mention` auto-embedding to workspace files; require confirmation
      before attaching outside-workspace or deny-listed paths (`~/.ssh`, `~/.aws`, `.env*`); show
      attachments before sending
- [x] **VULN-07** (#9): Check `is_file()`, stream file reads with size cap, and clamp
      `output_byte_limit` to 1 MB maximum
- [x] **VULN-09** (#9): Sanitize/escape or drop XML-like tag wrapper around `<editor-context>`

### Tier 4: Documentation

- [x] Threat model section in `docs/ARCHITECTURE.md` (local and remote/containerized topologies,
      IPI primary threat model, boundaries, cloud metadata guidance) (#15)
- [x] Track all items in this file (#15). Keep the ARCHITECTURE.md controls table in step as
      #9, #12 and #14 land

## Validate against real Goose (do this first)

- [ ] `honk doctor` resolves goose; `honk` connects and shows agent name/version
- [ ] Basic chat streams correctly; markdown renders
- [ ] Tool calls: titles/kinds/diffs look sensible for goose's developer extension
- [ ] Permission prompts appear (try `GOOSE_MODE=approve`) and Allow/Deny/Always work
- [x] Does goose expose modes (`/mode`) and/or a model config option (`/model`)? Yes: `mode`,
      `model`, `provider` and `thinking_effort` config options (1.61.1)
- [ ] Does goose use client `fs/*` / `terminal/*`, or only its own tools?
- [ ] Esc cancels a long turn cleanly
- [ ] `/load <id>` with a real goose session id (does goose advertise `loadSession`?)
- [ ] Editor context: does goose make use of the `<editor-context>` block and the resource link?
- [ ] Windows: PowerShell + Windows Terminal, and VS Code integrated terminal
- [ ] macOS: Terminal.app / iTerm2 / VS Code
- [ ] SSH: plain SSH session, and VS Code Remote-SSH integrated terminal (`/open` should work)

## Done (MVP)

- [x] uv + hatch project, ruff, strict pyright, pytest (+asyncio, +cov), CI matrix
      (3 OS × 3.13/3.14)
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

- [ ] **MCP Apps** (#16): ~~phase 1 detection + `/app` (#17)~~ → phase 2 browser bridge (#18;
      #11 is merged, so it's unblocked)
- [ ] **Autocomplete** in the prompt for `/commands` and `@paths` (Textual suggester or popup)
- [ ] **Auth**: handle `auth_methods` / `auth_required` on `session/new` (call `authenticate`)
- [x] **Session picker**: `session/list` (if supported) for `/load` without knowing the id
      (#33: `/load`, `honk --resume`, `honk --continue`)
- [ ] **Live terminal output** inside tool-call widgets (poll `TerminalManager` for embedded
      `terminal` content instead of just showing the id)
- [ ] **Diff review for client writes**: (absorbed into Tier 2 VULN-01 confirmation gate)
- [ ] ~~**Persist "allow always"** decisions per workspace~~ (dropped per security review on
      Issue #1: permissions remain ephemeral)
- [ ] **Steer a running turn** (goose-only, unstable extension). Today, typing while the
      agent is busy just shows "Agent is busy". With steer, Enter while busy would queue the
      text into the active run instead. Reference client: `docs/reference/acp_steer.py`
      (it auto-approves every permission, so copy the protocol details, not the handler).
  - **Protocol**: request `_goose/unstable/session/steer` with
    `{sessionId, expectedRunId, prompt: [ContentBlock…]}` → `{runId, messageId}`. In honk:
    `session.conn.ext_method("goose/unstable/session/steer", …)` (the SDK adds the `_`).
    Goose inserts it at the next gap between a model response and a tool call. A plain
    `session/prompt` during an active run is rejected by goose with "use steer".
  - **Run id**: from `session/update` → `session_info_update` with
    `_meta.goose.activeRunId` (run id on start, `null` on end). Steer accepted:
    `_meta.goose.queuedSteer = {messageId, runId}`. Delivered: `user_message_chunk` with the
    same `messageId` and `_meta.goose.steer`. Check how the SDK exposes `_meta` on these
    pydantic models (`field_meta` alias) before relying on it.
  - **UI plan**:
    - Track `active_run_id` in `HonkApp.on_session_update` (`session_info_update` branch).
    - While busy and a run id is known, `handle_submit` steers instead of warning. Show the
      text as a `UserMessage` marked "queued", then "delivered" when the matching
      `user_message_chunk` arrives.
    - Don't render that `user_message_chunk` a second time: today it's treated as replayed
      history and mounts a new `UserMessage`.
    - Esc still cancels.
  - **Edge cases**:
    - Steers not yet delivered are **dropped when the run ends**. On turn end, offer to resend
      them as the next normal prompt (or do it automatically).
    - A stale `expectedRunId` returns an error containing `actualRunId`. Refresh and retry
      once only.
    - Only works within one goose process. With `goose acp` over stdio, honk is the only
      client, which is fine. Steering a run started elsewhere would need `goose serve`; out
      of scope.
  - **Gating**:
    - Enable only after an `activeRunId` has been seen (no capability flag exists).
    - Add a config switch `[agent] steer = "auto" | "off"`, since the method name is
      "unstable".
    - Steer text goes through the same `@mention` / attachment rules as prompts (VULN-06).
  - **Tests** (per AGENTS.md): add steer handling and run-id `_meta` to
    `tests/fake_agent.py`. Cover queued → delivered, dropped-at-end, and stale-run-id in
    `test_session.py` and `test_app.py`.
  - **Validate against real goose**: confirm the `_meta` shapes and the error format.
- [ ] **Transcript export** (`/save` to markdown)
- [x] **Copy/paste**: copy on select (OSC 52 + helpers), large pastes as placeholders
- [ ] Image paste / `@image.png` as `ImageContentBlock` when the agent supports images

## Editor integration ideas (no extension required)

- [ ] Watch `state.vscdb` mtime and refresh context immediately instead of polling every 5s
- [ ] Remote-SSH: read the _client's_ editor state is impossible from the remote; consider an
      opt-in helper that forwards it, or rely on the `code` CLI + git (current behaviour)
- [ ] Selection/cursor: VS Code doesn't persist it in a readable way; would need an extension
      → see "optional companion extension" below
- [ ] ACP unstable `document/didOpen|didFocus` notifications: send editor context natively
      once goose supports them (needs `use_unstable_protocol=True`)
- [ ] JetBrains: read `.idea/workspace.xml` for open files (same best-effort approach)

## Later / maybe

- [ ] Evaluate [rustual](https://github.com/awareness10/rustual) (Rust-backed Textual
      drop-in) if rendering is still a bottleneck. Not needed for the 2026-11-19 freezes:
      those were blocking awaits and per-chunk re-renders, not GIL contention. It would also
      need vetting as a new dependency for locked-down machines.
- [ ] Optional tiny VS Code companion extension (selection, diagnostics, live active file)
      — only if the extension-free approach proves too limiting
- [ ] Multiple agents / switch agent at runtime
- [ ] MCP server passthrough in `session/new` from honk config
- [ ] Themes beyond Textual built-ins
- [ ] PyInstaller/zipapp single-file build for locked-down machines

## Known issues / caveats

- Pyright can't see a field the ACP SDK removed: its models define `__getattr__ -> Any`, so the
  read type-checks and fails at runtime. Only tests catch it: CI's on the locked version, the
  daily `latest-deps` job's on the newest.
- A new tool call's widget stays blank until its first `tool_call_update`:
  `ToolCallWidget._refresh` returns early in `on_mount` because `is_mounted` is still false.
- After a VS Code reconnect, a click made before any mouse movement can be ignored: that report
  only triggers the repair.
- VS Code writes editor state lazily, so the active file can lag.
- Under VS Code Remote-SSH, open-editor detection is unavailable (state lives on the client).
- Ctrl+C is bound to cancel/quit, not copy; selecting with the mouse copies instead.
