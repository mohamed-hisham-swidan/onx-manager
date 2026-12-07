# ADR-0020: Opt-in World Rehearsal and Chunk Error Scanning

**Status:** Accepted
**Date:** 2026-12-07
**Author:** ONX Manager Maintainers

## Context

An external reviewer on a Reddit post about ONX Manager’s upgrade Health Gate pointed out that a successful boot only exercises spawn-loaded state. Check 4 (`world_nbt`) reads world header metadata (`DataVersion`) from `level.dat`; it does not validate older regions that Minecraft may convert lazily when a player visits them weeks later on `main`. The reviewer suggested running branch test containers with `--forceUpgrade`.

Running it on every branch boot would create four problems:

- **False passes and limited coverage:** Minecraft’s `WorldUpdater` can log per-chunk I/O errors and still reach `Done` or exit with code `0`. The pass exercises DataFixerUpper (DFU) conversion, not the full runtime chunk-loading behavior of mods or plugins.
- **Timeouts:** Conversion runs before `Done`; a multi-gigabyte SMP world can exceed the standard 300–900 second boot timeout.
- **Storage amplification:** Rewriting every `.mca` region file triggers copy-on-write writes across the world, eroding reflink savings and risking `ENOSPC`.
- **Repeated conversion and downgrades:** Adding the flag to a reusable container command or `launch_config` reruns conversion on every resume or restart. Conversion is unsafe when `target_mc < source_mc`.

## Decision

- Keep Check 4 (`world_nbt`) bounded and label it **World Metadata (`level.dat`)**. Add dedicated chunk, region, and `WorldUpdater` error scanning to Check 1 (`startup_log`) and rehearsal verification.
- Offer `force_upgrade_world` as an opt-in, one-shot pre-pass in Advanced Mode `prepare-test`, only for forward Minecraft upgrades (`target_mc > source_mc`). Check for at least `1.15 × world size + 256 MiB` of free space before launching Docker.
- Run the pre-pass in a disposable container with no public ports and no restart policy; remove it on completion. Pass `--forceUpgrade` as a trailing server argument after `nogui`, never in JVM flags, lockfiles, `launch_config`, or a reusable branch container.
- Inspect the full conversion log before accepting the result. Any chunk, region, or DFU error fails the rehearsal even if Minecraft printed `Done` or exited with code `0`. Remove the disposable export on failure.
- Tie regular branch readiness to the current Docker start epoch. Report isolated test logs read-only under the selected server, branch and test identity; a passing test or accessible log does not prove the live world was captured or restored.

## Consequences

- Normal branch boots keep their existing timeout and storage profile. Rehearsal has a separate timeout and may need substantial additional disk space.
- Rehearsal produces verification evidence, not deployable world files or a guarantee of mod or plugin behavior. Sandbox world files never merge into `main`; it carries forward its live world state.

## Related

[ADR-0015: Upgrade Health Checks and Portable Sandboxes](0015-upgrade-health-gate-and-portable-sandboxes.md) and [ADR-0010: Simple and Advanced Server Modes](0010-simple-vs-advanced-mode.md).

Restore and backup proof are a separate scheduled decision in [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md).
