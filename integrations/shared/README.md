# Shared agent memory schemas

`schemas/` is the canonical source for Coding Session, Session, Task, and Decision
seed notes. Host packages carry copies so installation does not depend on a live
repository or another host package. Existing user schemas are never overwritten
by package generation; setup offers missing schemas with approval.

Run `uv run python scripts/sync_memory_schemas.py` after editing these sources.
Use `--check` for a read-only drift check. It checks every copy, so
`uv run python scripts/sync_memory_schemas.py --check` enforces consistency across hosts.

Claude Code bundles all four schemas. Codex bundles Coding Session, Task,
and Decision and retains its host-specific general `codex-session.md` schema.
Lifecycle envelopes and optional transcripts are not knowledge schemas.
