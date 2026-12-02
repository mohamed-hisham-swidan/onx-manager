# ADR-0027: Authoritative Host-State Layout, Allow-list v2.3 & Journaled Refresh/Rollback

**Status**: Accepted (Implemented)  
**Date**: 2026-11-18  
**Author**: Project Owner  

## Context

Storing panel-owned metadata, Git repositories, or lockfiles inside the container-writable `/data` directory exposes control-plane state to compromised server plugins or symlink traversal attacks. In addition, the earlier `PromoteCommitHandler` design (see [ADR-0018](0018-promote-atomicity-stop-guard.md)) mutated live files in place rather than staging a deterministic full export with crash-recoverable rollback.

## Decision

Separate panel-owned state from container-writable `/data`, enforce strict descriptor-relative path classification, and replace in-place promotion with Clean Export and journaled swaps:

1. **Authoritative Host-State Layout (`backend/app/core/host_state.py`)**: Store all panel-owned artifacts outside `/data` under a `0700` POSIX host-state root (`HostStateLayout`): `server-meta/`, `cas/`, `lec/`, `class-c-vault/`, `repos/`, `locks/`, `journal/`, `quarantine/`, and `data-templates/`, validated against symlink/reparse traversal.
2. **Allow-list v2.3 (`backend/app/core/allowlist.py`)**: Classify every server path into Class A (code/JARs → CAS + lockfile), Class B (configs → Git), Class C (runtime/world/player state → encrypted vault), Class D (ephemeral/ignored), or Class E (forbidden/hostile), using TOCTOU-free descriptor-relative traversal (`open_safe_path_fd` with `O_DIRECTORY | O_NOFOLLOW`).
3. **Clean Export, Journaled Swap & Automatic Rollback**: Build a deterministic staged tree (`clean_export.py`), carry live runtime state, swap live and staged directories atomically via `directory_swap.py` and `refresh_journal.py` with startup crash recovery (`refresh_recovery.py`), and automatically roll back via `refresh_orchestrator.py` if post-refresh health verification fails.

## Consequences

- **Positive**: Containerized Minecraft processes can never tamper with Git repos, CAS artifacts, vaults, or refresh journals; interrupted swaps recover deterministically on backend restart.
- **Trade-off**: Operators using Docker-outside-of-Docker (DooD) must configure `ONX_HOST_STATE_HOST_DIR` alongside `ONX_HOST_DATA_DIR` so sibling containers resolve bind mounts correctly.

## Verified References

- `backend/app/core/host_state.py`, `backend/app/core/allowlist.py`
- `backend/app/modules/versioning/infrastructure/clean_export.py`, `directory_swap.py`, `refresh_journal.py`
- `backend/app/modules/versioning/application/refresh_orchestrator.py`, `refresh_recovery.py`, `repo_lease.py`
- Alembic migrations `b1e2100000026`, `b1e2100000027`, `b1e2100000028`
