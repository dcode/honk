# ADR-0002: Standing Grants replace the agent's "always allow"

- **Status:** Accepted
- **Date:** 2026-11-15 (decided in #1); recorded 2026-11-29
- **Deciders:** dcode, with review in #1

## Context

ACP permission requests offer `allow_always` / `reject_always` options. If the client
sends `allow_always` back, the **agent** records the rule (Goose writes it to its own
config, permanently) and stops asking. honk then can't see, scope or revoke it.

honk's first version cached "always" itself, keyed on `kind:name-or-title`. #1 found
two problems with that:

- **Too broad.** It ignored arguments and lasted the whole session. One "Always" on a
  shell tool approved every later command, including one from an injected prompt.
- **Too loose.** Falling back to the free-text `title` made the key whatever the agent
  chose to write.

## Decision

A user's "Always" becomes a **Standing Grant** held by honk:

1. **Keyed strictly on `(kind, name)`.** No `name`, no grant: the "Always" option isn't
   shown.
2. **Scoped by kind:**
   - file tools (`read`, `edit`, `delete`, `move`, `search`): only for the directories of
     the call's `locations` (which are then required), matching later calls only if
     *all* their resolved locations fall inside;
   - `execute`: until the end of the current **Turn**, with an explicit "any command,
     this Turn" warning on the button;
   - other kinds: for the session.
3. **The agent never records a rule.** Whenever honk approves on the user's behalf
   (Standing Grant, `auto_approve`, `--yolo`) *or* the user picks "Always", the agent
   receives its `allow_once` option. If the agent offers no `allow_once`, honk asks
   the user instead of auto-answering with `allow_always`.
4. **Visible and revocable.** Active grants show in the status bar; `/permissions`
   lists them and `/permissions revoke <N|name|all>` / `clear` removes them.
5. **Never persisted.** Grants live in memory for the session (persisting "allow
   always" was dropped from the roadmap).

## Consequences

- **Good:** "Always" can no longer quietly turn into permanent, unscoped approval,
  either in honk or in the agent's config.
- **Good:** an injected prompt can't use a shell grant beyond the Turn the user was
  watching.
- **Cost:** more prompts: once per Turn for shell tools, and again for edits in a new
  directory.
- **Cost:** an agent that only offers `allow_always` (no `allow_once`) always prompts.
- **Limit:** grants depend on the agent's `kind` and `name` being honest. That holds for
  the prompt-injection threat (the agent's own metadata), not against a malicious agent;
  see ADR-0001 for where the boundary is enforced.
