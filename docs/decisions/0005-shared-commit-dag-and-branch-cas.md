# ADR-0005: Shared Commit Graph and Safe Branch Updates

**Status:** Accepted
**Date:** 2026-09-17
**Author:** ONX Manager Maintainers

## Context

Branches can fork and merge without copying history. Concurrent writers must not silently replace each other’s work.

## Decision

- Store immutable commits in a shared directed acyclic graph. A revision resolves to an immutable commit; its materialization is an isolated working directory, not the revision itself.
- Branches move from created to active on their first commit and can be archived. Advance the head only if it still matches the expected commit and the branch is not archived. Metadata updates cannot advance the head.
- Keep `main` unprotected by default (`is_protected=False`, opt-in branch protection per server) and record historical commit restores as forward-restore commits rather than rewriting history.
- Permit live worktree edits (`Settings`, `Files → Configs`, `Plugins/Mods`) on running non-main branches serialized under `RepoLeaseManager` while keeping the mounted container export under the server's `.onx` directory (`branch-exports/<runtime-id>`) isolated. Sync tracked files and add-ons on normal restart while preserving worlds and Class-C state, keep destructive operations (`Delete`, `Archive`, `Change Version`, `Modpack Install`, port reallocation) locked while running, and honor the branch's real `server.properties` (`white-list` / `enforce-whitelist`) without forced-whitelist overrides.

## Consequences

- Merges can record multiple parents while preserving existing linear history.
- A competing head update returns HTTP 409. The operator must reload and decide whether to retry; the system does not silently rebase the change.
