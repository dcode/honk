# honk — notes for AI assistants (and future me)

- Python ≥3.13, uv for everything, hatch build backend. Never `pip install`.
- Checks (all must pass before committing):
  `uv run ruff format src tests && uv run ruff check src tests && uv run pyright && uv run pytest`
- pyright is **strict**; the ACP SDK's pydantic unions sometimes need `# type: ignore[...]` at
  the `match update.session_update` dispatch in `tui/app.py` — keep those localized.
- Use parenthesized `except (A, B):` — PEP 758 bare commas are 3.14-only.
- New protocol behaviour: add a branch to `tests/fake_agent.py` and test through
  `tests/test_session.py` (no UI) and `tests/test_app.py` (Textual pilot).
- Keep `docs/ROADMAP.md` current: update "Where I left off" at the end of every work session
  and tick/add checklist items.
- Design rationale lives in `docs/ARCHITECTURE.md`.
