# ADR-0034: Two-Tier Backups, AES-256-GCM Envelope Encryption & Pinned Safety Locks

**Status**: Accepted (Implemented)  
**Date**: 2026-11-21  
**Author**: Project Owner  

## Context

A single flat backup mechanism forces a trade-off between fast local recovery points (needed before upgrades or mode conversions) and portable, encrypted long-term archives suitable for off-host S3 storage. Additionally, retention cleanup or manual deletion could accidentally remove a pre-upgrade or pre-conversion safety backup while an unconfirmed operation still depended on it for rollback.

## Decision

Implement a **two-tier backup architecture** with envelope encryption and pinned delete protection:

1. **Tier-1 Local Snapshots (`tier1_snapshot.py`)**: Fast local directory snapshots (using opportunistic `FICLONE` reflinks on supported filesystems with portable copy fallback) for rapid point-in-time recovery.
2. **Tier-2 Encrypted Archives (`tier2_archive.py`, `envelope_crypto.py`)**: Chunked AES-256-GCM envelope-encrypted archives using per-archive DEKs wrapped by `ONX_MASTER_KEK`, with SHA-256 integrity verification and support for local or S3-compatible storage (`aioboto3`).
3. **Two-Tier Restore (`two_tier_restore.py`)**: Unified restore pipeline supporting both Tier-1 snapshots and Tier-2 encrypted archives with same-filesystem atomic staging ([ADR-0012](0012-same-filesystem-staging-for-atomic-swaps.md)).
4. **Pinned Rollback Protection (`b1e2100000025`, `7b1197a`)**: Add `backup_jobs.pinned` and `backup_jobs.tier` (`b1e2100000032`) so pre-upgrade and pre-conversion safety backups cannot be deleted by users or retention policies until explicitly unpinned/confirmed, and expose lock state in the UI.

## Consequences

- **Positive**: Fast local rollback points without sacrificing encrypted off-host durability, and strong protection against accidental deletion of active rollback artifacts.
- **Trade-off**: Operators must back up `backend/config/master_kek.key` (or `ONX_MASTER_KEK`) and `backup_encryption_key.bin`; losing these keys renders existing encrypted Tier-2 archives unrecoverable.

## Verified References

- Commits `8b1dfd5` (`feat(p7-1): two-tier backups with envelope encryption`), `721ae7e`, `7b1197a` (`feat(backups): protect pinned safety artifacts and expose lock state`)
- `backend/app/modules/backup/infrastructure/tier1_snapshot.py`, `tier2_archive.py`, `envelope_crypto.py`
- `backend/app/modules/backup/application/two_tier_restore.py`
- Alembic migrations `b1e2100000025` (`backup_jobs.pinned`), `b1e2100000032` (`backup_jobs.tier`)
