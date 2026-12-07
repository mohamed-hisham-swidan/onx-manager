# ADR-0015: Upgrade Health Checks and Portable Sandboxes

**Status:** Accepted
**Date:** 2026-11-26
**Author:** ONX Manager Maintainers

## Context

A container being up does not show that Minecraft is ready or that its world loaded. Sandboxes should not require a specific copy-on-write filesystem.

## Decision

- Use a bounded five-check gate: startup logs, local Minecraft Server List Ping (SLP), an RCON save when enabled, world metadata integrity, and an optional external reachability check. Use Python’s standard library for SLP rather than a bot runtime.
- Use reflinks when supported and ordinary copies otherwise. Filesystem portability does not expand Advanced Mode beyond supported POSIX backends.
- Bind startup evidence to the current Docker start epoch and check the intended game and loader versions where available; do not reuse previous-boot readiness. Isolated port and probe routing differ from primary and DooD runtimes. Keep test logs tied to the selected test with read-only access, and reject addons with bytecode above the selected Java runtime.

## Consequences

- Built-in health verification does not require bot credentials. An optional external reachability failure warns rather than failing otherwise successful local checks.
- Without reflinks, isolated copies use more time and storage.
- These checks are bounded observations, not proof of runtime absence, backup recoverability or safety of every chunk. [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md) schedules separate recovery and liveness proof.

## Related

[ADR-0010: Simple and Advanced Server Modes](0010-simple-vs-advanced-mode.md) and [ADR-0020: Opt-in World Rehearsal and Chunk Error Scanning](0020-opt-in-world-rehearsal-and-chunk-error-scanning.md).
