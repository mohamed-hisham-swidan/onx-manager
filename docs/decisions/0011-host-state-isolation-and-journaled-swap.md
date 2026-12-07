# ADR-0011: Host-State Isolation and Journaled Refresh

**Status:** Accepted
**Date:** 2026-11-18
**Author:** ONX Manager Maintainers

## Context

Minecraft can write to `/data`. That access must not extend to panel-owned metadata, tracked configuration in Git, or recovery records.

## Decision

- Keep panel state outside `/data` under a POSIX `0700` root. Classify paths by allow-list: A artifacts into the content-addressed store, B configuration into Git, C mutable world and player data into the persistent dataset and encrypted vault, D ephemeral data ignored, and E forbidden. Mutable data cannot overwrite tracked configuration or rewrite history.
- Use Clean Export to stage the replacement and carry forward live state. Refresh uses a directory exchange where supported or two journaled renames on the same filesystem otherwise. The current refresh path tracks carry and rollback progress, but a journal phase or path alone is not proof of a retained generation. Ordinary restore and refresh do not yet share the same startup replay coverage.

## Consequences

- Servers cannot write directly to panel-owned Git, artifact, vault, or journal stores through their data mount.
- Refresh needs space for a replacement and a recoverable prior state. The two-rename fallback is not atomic. [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md) schedules a common durable authority, verified recovery admission and per-server fencing.
