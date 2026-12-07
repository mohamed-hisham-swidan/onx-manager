# ADR-0021: Transactional Recovery and Fail-Closed Liveness

**Status:** Accepted — Scheduled for v0.1.1 (Wave 0)
**Date:** 2026-12-07
**Author:** ONX Manager Maintainers

## Current Baseline

Refresh can record a restore point from a legacy backup ID even when the job failed. Two-tier restore can exchange directories and then delete the old live tree if writing completion fails. Startup does not discover every restore journal, and some runtime inspection failures are treated as stopped.

## Target Decision

- **D02/D03 (Wave 0):** Require a readable, decryptable as applicable, manifest-checked artifact before crossing the live or main-ref mutation boundary. Bind the immutable receipt to the exact server, source generation, world inventory and restore scope. Require positive stop evidence by default for mandatory capture. Pin the previous live tree and its dependencies through durable confirmation and required rehearsal. Distinguish **verified bytes**, **recoverable** (the required inputs can reconstruct this scope), and **tested boot** (a recovered copy actually booted under the declared runtime) across the API and UI. An ID, pin or green startup badge alone is not proof.
- **D05 (Wave 0):** Use a durable per-operation filesystem journal as authority and SQLite as a repairable projection. Persist fenced intent before side effects, including old and new tree, ref and lockfile generations. Mark both trees so their identities do not depend on their pathnames. Sync staged data, the journal and affected parent directories at the required boundaries. Discover restore, refresh and rollback intents at startup before admitting lifecycle or mutation for each server. Replay verified transitions idempotently; fence only the ambiguous server, keep all candidate trees, and retry identity-checked cleanup only after durable settlement.
- **D04 (Waves 0 and 3):** On unknown Docker/runtime liveness, fail closed. An admin can explicitly acknowledge and audit an emergency manual maintenance override, but it cannot turn unknown into verified stopped or bypass automatic refresh/rollback gates (Wave 0). Discover probable world roots, require operator confirmation and allow manually declared roots for layouts such as Multiverse (Wave 3).

## Consequences

Backup and restore must declare, per scope, whether Class A artifacts and the matching lockfile are included or retained and whether absent entries are left alone or intentionally removed. A partial restore cannot imply deletion outside its scope. Waves 2–3 unify capture and scope and keep online capture deferred behind real-world QA under [ADR-0017](0017-two-tier-encrypted-backups.md); Wave 3 adds durable capacity admission and reattachment under [ADR-0023](0023-https-ingress-private-api-and-async-operations.md).
