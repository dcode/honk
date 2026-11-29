# ADR-0001: Client RPCs are an authorization boundary

- **Status:** Accepted
- **Date:** 2026-11-15 (decided in #1); recorded 2026-11-29
- **Deciders:** dcode, with review in #1

## Context

honk is an ACP **client**. Besides showing the conversation, it implements methods the
agent calls *on honk*: `fs/read_text_file`, `fs/write_text_file` and `terminal/*`.
These **Client RPCs** read and write files and run commands on the machine honk runs on.

The first security review (#1) asked how far to trust the agent. Two deployments behave
differently:

1. **Local agent** (`goose acp` started by honk, same OS user). A compromised agent can
   already run commands and write files directly; honk's handlers grant it nothing new.
   The realistic threat is an honest agent steered by **prompt injection** from untrusted
   content. It still follows the protocol and asks permission when its own policy says to.
2. **Agent in a container, VM or on another host** (e.g. `--agent "docker run -i … goose
   acp"`). honk's Client RPCs are then the agent's *only* way onto the user's machine.

The protocol doesn't connect the two: `terminal/create` and `fs/write_text_file` carry
no `toolCallId`, so a client can't tell which permission request, if any, covered a call.

## Decision

Treat honk's Client RPC handlers as an **authorization boundary**, designed to hold even
against an agent that ignores the protocol, because deployment 2 makes them the only one.

Concretely:

- **Enforce, don't just advertise.** Whatever honk offers at `initialize` (`[client]`,
  #8), the handlers check it themselves and reject anything else with
  `method_not_found`.
- **No action outside a Turn.** Client RPCs that act (read, write, create a terminal) are
  refused when no Turn is active (#11).
- **Writes and commands need local authorization.** `fs/write_text_file` and
  `terminal/create` go through honk's own permission decision. An agent-side permission
  request only counts if it *exactly* matches the call, and only once (Prior Approval,
  #11).
- **What's approved is what's shown.** The permission dialog shows the full input and the
  real effect (diff, command line, environment), never a summary the agent chose (#6).
- Supporting rules live in their own tickets: Protected/Sensitive Paths (#13), the
  dangerous-environment-variable check (#12), resource caps (#9).

## Consequences

- **Good:** the same rules protect both deployments. A sandboxed agent can be limited to
  `[client] fs = "read-only"`, `terminal = false` and can't get around it.
- **Good:** the protocol gap (no `toolCallId` on Client RPCs) is closed on honk's side by
  matching exact targets, not by trusting the agent's account of what it's doing.
- **Cost:** more prompts for users who don't use `auto_approve` or Standing Grants;
  mitigated by Prior Approval de-duplication and Standing Grants (#10, ADR-0002).
- **Limit, stated plainly:** for a *local* agent this is defence in depth, not
  containment. Its own tools (e.g. Goose's developer extension) don't go through honk.
  The threat model is in `docs/ARCHITECTURE.md` (#15).
