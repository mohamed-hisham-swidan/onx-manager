# ADR-0017: Two-Tier Backups and Safe Restore

**Status:** Accepted
**Date:** 2026-11-21
**Author:** ONX Manager Maintainers

## Context

Fast rollback and portable off-host recovery have different storage and restore costs. A backup used for rollback must not disappear during retention cleanup.

## Decision

- Use Tier 1 for fast local snapshots. Use Tier 2 for portable archives on local or S3-compatible storage, with AES-256-GCM envelope encryption when encrypted. The master key-encryption key wraps archive keys and protects vault data; it can be supplied from a file. The separate backup encryption key protects only backups encrypted with that key.
- Restore by staging on the target filesystem before replacement. Pin upgrade and conversion recovery points until they are released, so neither manual deletion nor retention can remove them.

## Consequences

- Local restores can be fast without sacrificing encrypted off-host storage.
- Back up the relevant keys separately: losing an encryption key makes the artifacts it protects unrecoverable.
