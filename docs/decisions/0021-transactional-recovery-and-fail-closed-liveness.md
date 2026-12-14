# ADR-0021: Transactional Recovery and Fail-Closed Liveness

**Status:** Accepted
**Date:** 2026-12-07
**Author:** ONX Manager Maintainers

## Context

An artifact ID is not recovery proof. Interrupted swaps and unavailable Docker inspection must preserve the last known good tree and prevent overlapping mutations.

## Decision

- Require a readable, decryptable as applicable, manifest-checked artifact before crossing the live or main-ref mutation boundary. Bind the immutable receipt to the exact server, source generation, world inventory and restore scope. Require positive stop evidence by default for mandatory capture. Pin the previous live tree and its dependencies through durable confirmation and required rehearsal. Distinguish **verified bytes**, **recoverable** (the required inputs can reconstruct this scope), and **tested boot** (a recovered copy actually booted under the declared runtime) across the API and UI. An ID, pin or green startup badge alone is not proof.
- Use a durable per-operation filesystem journal as authority and SQLite as a repairable projection. Persist fenced intent before side effects, including old and new tree, ref and lockfile generations. Mark both trees so their identities do not depend on their pathnames. Sync staged data, the journal and affected parent directories at the required boundaries. Discover restore, refresh and rollback intents at startup before admitting lifecycle or mutation for each server. Replay verified transitions idempotently; fence only the ambiguous server, keep all candidate trees, and retry identity-checked cleanup only after durable settlement.
- On unknown Docker/runtime liveness, fail closed. An admin can explicitly acknowledge and audit an emergency manual maintenance override, but it cannot turn unknown into verified stopped or bypass automatic refresh/rollback gates. Discover probable world roots, require operator confirmation and allow manually declared roots for layouts such as Multiverse.
- Detect external container crashes continuously without spurious replay loops: startup reconciliation reattaches `RuntimeSupervisor` in running-watch mode for verified live `main` containers, `MetricsCollector` triggers confirmed Docker liveness checks for both `main` and non-main containers while suppressing competing exit claims during active `Stop`/`Restart` leases, and `console_stream.py` terminates cleanly once container exit is confirmed instead of re-attaching with `--tail`.

## Consequences

Capture and restore use confirmed world scope. Scope declares which Class A assets and lockfiles are included and what can be deleted; partial restore does not authorize deletion outside its scope. Keep online capture deferred under [ADR-0017](0017-two-tier-encrypted-backups.md). Verified bytes and a test boot do not prove all chunks or external state. The [release gate](../roadmap/v0.1.1.md#release-gate) still requires representative restore and off-host evidence.
