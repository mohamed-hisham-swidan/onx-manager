# ADR-0017: Two-Tier Backups and Safe Restore

**Status:** Accepted
**Date:** 2026-11-21
**Author:** ONX Manager Maintainers

## Context

Fast rollback and portable off-host recovery have different storage and restore costs. A backup used for rollback must not disappear during retention cleanup.

## Decision

- Use Tier 1 for fast local snapshots. Use Tier 2 for portable archives on local or S3-compatible storage, with AES-256-GCM envelope encryption when encrypted. The master key-encryption key wraps archive keys and protects vault data; it can be supplied from a file. The separate backup encryption key protects only backups encrypted with that key.
- Restore by staging on the target filesystem before replacement. Pin upgrade and conversion recovery points until they are released, so neither manual deletion nor retention can remove them.

## Current Baseline

The explicit snapshot and archive engines coexist with legacy encrypted tar, which still handles ordinary manual and scheduled requests. They do not yet share capture, scope or replay guarantees; a successful running-server capture does not prove application consistency.

## Consequences

- Local restores can be fast without sacrificing encrypted off-host storage.
- Back up the relevant keys separately: losing an encryption key makes the artifacts it protects unrecoverable.

## Planned v0.1.1 Amendment (Waves 0, 2 and 3)

- Default mandatory backups to positively stopped capture (Wave 0). Use one scope and capture contract across manual, scheduled and mandatory backups, with Tier 1 local snapshots and Tier 2 portable archives (Waves 2–3). Label online capture as opt-in only after real 5–50 GB and plugin-state QA proves acknowledged quiesce/snapshot with a timeout and durable `save-on` resume. External SQL is out of scope unless integrated. Declare recoverability, deletion behavior and pin release under [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md).
- Use an explicit timezone, translate UI weekdays to APScheduler 3.x numbering, and show last successful backup separately from dispatch (Wave 2). Automatically retire schedules when their server is deleted; ask whether to delete or archive existing backups and templates (Wave 3). No legacy `v0.1.0` cron migration: recreate needed schedules deliberately.
