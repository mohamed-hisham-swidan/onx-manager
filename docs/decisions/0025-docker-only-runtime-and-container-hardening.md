# ADR-0025: Docker-Only Server Runtime & Uniform Container Hardening

**Status**: Accepted (Implemented)  
**Date**: 2026-11-20  
**Author**: Project Owner  

## Context

Maintaining parallel local host execution providers (`LocalLinuxProvider` with `tmux` and `LocalWindowsProvider` with `cmd.exe`/Win32 PIDs) alongside `DockerProvider` created significant security, isolation, and maintenance drift: host Java processes could escape `/data`, lacked uniform cgroup/PID caps, and required fragile OS-specific process management.

## Decision

Consolidate all Minecraft server execution onto **`DockerProvider`** as the sole active local runtime provider and enforce uniform container hardening across all Docker spawn paths:

1. **Remove Local Host Providers**: Delete `LocalLinuxProvider` (`local.py`) and `LocalWindowsProvider` (`local_windows.py`), remove `tmux`/Win32 console-stream fallbacks, and retain P6-1 migration guards for legacy local servers (`a0f6dbb`, `109b168`). This supersedes the local-provider retention clause of [ADR-0015](0015-runtime-entity-and-server-provider-relationship.md).
2. **Uniform Container Hardening (`backend/app/core/container_hardening.py`)**: Enforce a shared hardening baseline across server, installer, isolated branch/test, and verification containers via `hardening_args()`, `resolve_non_root_user()`, `validate_data_only_mounts()`, and `prepare_data_ownership()`:
   - `--cap-drop=ALL`
   - `--security-opt=no-new-privileges:true`
   - `--pids-limit` cap
   - Non-root `--user <uid>:<gid>` execution
   - Single `/data`-only bind mount with validated host mount sources
3. **Profile-Aware Host Resource Budgeting**: Enforce host RAM/CPU admission budgeting via `backend/app/core/resource_budget.py` (`ec01766`).

## Consequences

- **Positive**: Uniform security boundary across Linux, macOS, and Windows (via Docker Desktop), deterministic Java runtime image selection, and elimination of ~3,800 lines of fragile host-process/tmux code.
- **Trade-off**: Docker Engine (or Docker Desktop on macOS/Windows) is a hard prerequisite for running Minecraft servers.

## Verified References

- Commits `a0f6dbb`, `109b168`, `ec01766`
- `backend/app/core/container_hardening.py`, `backend/app/core/resource_budget.py`, `backend/app/modules/server/infrastructure/console_stream.py`, `contracts/config.schema.json`
