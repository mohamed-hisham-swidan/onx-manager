# ADR-0017: Two-Tier Backups and Safe Restore

**Status:** Accepted
**Date:** 2026-11-21
**Author:** ONX Manager Maintainers

## Context

Fast rollback and portable off-host recovery have different storage and restore costs. A backup used for rollback must not disappear during retention cleanup.

## Decision

- Use Tier 1 for fast local snapshots. Use Tier 2 for portable archives on local or S3-compatible storage, with AES-256-GCM envelope encryption when encrypted. The master key-encryption key wraps archive keys and protects vault data; it can be supplied from a file. The separate backup encryption key protects only backups encrypted with that key.
- Restore by staging on the target filesystem before replacement. Pin upgrade and conversion recovery points until they are released, so neither manual deletion nor retention can remove them.

## Capture and Restore Evidence

Mandatory backups require positive stop evidence and a verified artifact for the required restore scope. Distinguish verified bytes, recoverable capture and tested boot. A successful archive or running-server capture is not proof of application consistency. See [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md).

## Consequences

- Local restores can be fast without sacrificing encrypted off-host storage.
- Back up the relevant keys separately: losing an encryption key makes the artifacts it protects unrecoverable.

## Scheduling and Deferred Online Capture

- Schedules record explicit timezones, translate weekdays to APScheduler numbering and show last successful backup separately from dispatch. Deleting a server retires its schedules and requires a backup/template disposition. Recreate ambiguous legacy cron expressions instead of migrating them.
- Online capture is deferred pending representative 5–50 GB world and plugin-state QA with bounded, durable save resumption. External SQL is out of scope unless integrated.
