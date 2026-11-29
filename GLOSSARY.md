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
  `.git/hooks`, `.git/config`, honk's own config) (#13).

**Sensitive Path**
: A path honk writes only after an explicit confirmation naming it (for example
  `.vscode/`, `.env*`) (#13).

**MCP App**
: An interactive HTML UI an MCP server attaches to a tool result. Goose marks it with
  `_meta.goose.mcpApp` on the `tool_call_update` (#16).
