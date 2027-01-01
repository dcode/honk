# Glossary

Terms used in honk's code, issues and docs. Use these words, not synonyms.

**Agent**
: The ACP agent process honk talks to, normally `goose acp`. honk is the ACP *client*.

**Client RPC**
: A method the agent calls *on honk*: `fs/read_text_file`, `fs/write_text_file`,
  `terminal/*`. These act on the user's machine and are an authorization boundary
  (ADR-0001). Not to be confused with tools the agent runs itself.

**Capability toggle**
: The `[client]` settings (`fs = "read-write" | "read-only" | "off"`, `terminal`) that
  decide which Client RPCs honk offers at `initialize` and accepts afterwards (#8).

**Turn**
: One `session/prompt` request from honk to the agent, from sending it until its
  response (and the updates before it) have been processed. Turn-scoped state, such as
  Prior Approvals and `execute` Standing Grants, ends with the Turn. *Avoid:* "run",
  "request".

**Active-Turn gate**
: The rule that acting Client RPCs are refused when no Turn is active (#11).

**Permission request**
: The agent's `session/request_permission` call asking the user to approve a tool call.
  The agent sends it voluntarily; honk can't rely on it happening.

**Prior Approval**
: A single-use, Turn-scoped record that the user approved a specific tool call through a
  Permission request, holding its exact target: `(resolved path, new text)` for an edit or
  `(command, args, resolved cwd, env)` for execution. It lets exactly one matching Client
  RPC through without a second prompt (#11).

**Standing Grant**
: A user's "Always" decision for one tool, keyed on `(kind, name)`. File-tool grants are
  limited to directories and last for the session; `execute` grants last until the end of
  the Turn. Listed and revoked with `/permissions` (#10, ADR-0002). *Avoid:* "always
  rule", "allow-list entry".

**Protected Path**
: A path honk never writes through Client RPCs, whatever the user approves (for example
  `.git/{hooks,config,info}` including a worktree's or submodule's, `.gitmodules`, honk's own
  config, VS Code `User/` settings) (#13). Even `--yolo` doesn't unlock it.

**Sensitive Path**
: A path honk writes only after an explicit confirmation naming it (for example
  `.vscode/`, `.idea/`, `.venv/`, `.env*`, `.envrc`) (#13). Only Allow once or Deny: no
  Standing Grant or `auto_approve`; `--yolo` skips it.

**Credential Path**
: A path that looks like a secret store: `.ssh/`, `.aws/`, `.gnupg/`, `.kube/`,
  `.config/gcloud/`, `.docker/config.json`, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`,
  `*.pem`, `*.key`, `*.p12`, `*.pfx` (#14). Only `@mention` attachments use it.

**Flagged mention**
: An `@mention` that resolves (symlinks followed) outside the workspace, or to a Credential,
  Sensitive or Protected Path. It is shown as `⚠` and never embedded without the user choosing
  Embed (or `--yolo`) (#14). *Avoid:* "unsafe mention".

**Dangerous Variable**
: An environment variable in a command's requested `env` that can change what actually runs:
  loader, shell-startup, interpreter and git variables (`LD_*`, `DYLD_*`, `BASH_ENV`,
  `PYTHON*`, `NODE_OPTIONS`, `GIT_CONFIG*`, ...) or a changed `PATH` (#12). Forces an Allow
  once / Deny naming it; no `auto_approve`, Standing Grant or Prior Approval; `--yolo` skips
  it. The list is best-effort.

**Provider**
: The LLM service the Agent sends a session's model calls to (Goose's `google`, `openai`,
  a custom OpenAI-compatible endpoint, ...). Chosen per session through the Agent's
  `provider` config option when it advertises one, together with a model from that
  provider's list (#32). *Avoid:* "backend", "vendor".

**MCP App**
: An interactive HTML UI an MCP server attaches to a tool result. Goose marks it with
  `_meta.goose.mcpApp` on the `tool_call_update` (#16).

**Rate-limit proxy**
: `honk proxy serve`: a loopback reverse proxy in front of the LLM gateway that keeps every
  client on one API key under its quotas (#24, ADR-0003).

**Credits**
: The gateway's daily currency: `input_tokens × input_weight + output_tokens × output_weight`,
  with per-model weights from `/v1/models` `credit_weights`. Budgeted over a rolling 24 hours.
  *Avoid:* "cost", "spend" (no money is involved).

**Provider wait**
: Goose sleeping for a 429's `Retry-After` before it retries a model call, silent over ACP. One
  longer than two minutes means a used-up quota, not a Burst limit, and ends the Turn with an
  error (#52).

**Burst limit**
: Any per-minute quota (requests or tokens per minute) or the concurrency cap. The proxy
  waits for these, and retries upstream 429s for them. Contrast with the daily credit
  budget, which fails fast.
