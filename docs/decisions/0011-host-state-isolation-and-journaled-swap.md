# ADR-0011: Host-State Isolation and Journaled Refresh

**Status:** Accepted
**Date:** 2026-11-18
**Author:** ONX Manager Maintainers

## Context

Minecraft can write to `/data`. That access must not extend to panel-owned metadata, tracked configuration in Git, or recovery records.

## Decision

- Keep panel state outside `/data` under a POSIX `0700` root. Classify paths by allow-list: A artifacts into the content-addressed store, B configuration into Git, C mutable world and player data into the persistent dataset and encrypted vault, D ephemeral data ignored, and E forbidden. Mutable data cannot overwrite tracked configuration or rewrite history.
- Use Clean Export to stage a replacement and carry resolved live-state changes. Swap by directory exchange where supported or by journaled renames on the same filesystem otherwise. A journal phase or pathname alone is not proof that a generation is retained; startup recovery checks durable intent and tree identities.
- Harden filesystem access against symlink and TOCTOU races across platforms: on POSIX, traverse server-relative paths descriptor-by-descriptor with `O_NOFOLLOW`, `dir_fd`, and `(st_dev, st_ino)` identity verification (`open_safe_path_fd`); on Windows, reject reparse points and junctions with containment-verified path guards (`safe_paths.py`).

## Consequences

- Servers cannot write directly to panel-owned Git, artifact, vault, or journal stores through their data mount.
- Refresh needs space for a replacement and a recoverable prior state. The two-rename fallback is not atomic. [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md) governs common recovery admission and per-server fencing.
