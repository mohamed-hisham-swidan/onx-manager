# ADR-0026: Simple vs. Advanced Server Modes & POSIX-Only Advanced Gate

**Status**: Accepted (Implemented)  
**Date**: 2026-11-20  
**Author**: Project Owner  

## Context

Not every Minecraft host wants Git repositories, branch protection, or multi-stage exports for a casual survival server; conversely, power users running modded or production servers need isolated branches, 3-way config merges, and rollback safety. Meanwhile, native-Git worktrees, POSIX `0700` host-state permissions, `flock` leases, and descriptor-relative `O_NOFOLLOW` traversal rely on POSIX filesystem semantics that do not map cleanly to Windows.

## Decision

Introduce an explicit per-server **`ServerMode`** (`simple` vs `advanced`) with a fail-closed POSIX platform gate:

1. **Simple Mode (`ServerMode.SIMPLE`)**: Default zero-friction mode with no Git repository overhead. Versioning endpoints return HTTP `409` for Simple Mode servers.
2. **Advanced Mode (`ServerMode.ADVANCED`)**: Git-backed server engineering (**Git & Versioning**) with bare/worktree Git repos, protected `main`, structured 3-way merges, isolated branch runtimes, encrypted live-state snapshots, and GitHub sync.
3. **POSIX-Only Default Gate**: `AppSettings.advanced_mode_enabled` in `backend/app/core/config.py` defaults to `os.name == "posix"`. Windows hosts remain Simple-only fail-closed at server creation (`create_server.py`) and import (`import_server.py`), while users on Windows can connect the Desktop App remotely to a Linux VPS for full Advanced Mode.
4. **Live Conversion**: Provide `/api/v1/servers/{id}/convert/to-advanced` and `/api/v1/servers/{id}/convert/to-simple` (`conversion_service.py`, `76484e0`) with pinned safety backups before mode transitions.

## Consequences

- **Positive**: Casual users get a clean, fast experience without Git concepts; Linux/macOS operators get full GitOps workflows; Windows avoids brittle POSIX emulation bugs.
- **Trade-off**: Windows native hosts cannot run Advanced Mode locally and must use Simple Mode or connect remotely to a POSIX host.

## Verified References

- Commits `76484e0`, `721ae7e`
- `backend/app/core/config.py` (`advanced_mode_enabled`), `backend/app/modules/server/domain/value_objects.py` (`ServerMode`), `backend/app/modules/server/application/commands/create_server.py`, `backend/app/modules/backup/application/services/conversion_service.py`
- Alembic migration `b1e2100000024` (`servers.mode`)
