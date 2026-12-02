# ADR-0032: Pure-Python SLP 5-Check Health Gate & Standard-FS Sandboxes

**Status**: Accepted (Implemented)  
**Date**: 2026-11-26  
**Author**: Project Owner  

## Context

Earlier versioning prototypes explored Node.js Mineflayer / FakePlayer bot probes for post-upgrade verification and CoW-specific Btrfs/ZFS snapshots for sandbox materialization. Requiring Node.js bot containers or Btrfs/ZFS filesystems as hard prerequisites for Change Version and Branch Runtimes would break standard `ext4`, `xfs`, APFS, and Windows/Docker Desktop deployments and fail on `online-mode=true` servers.

## Decision

Decouple **Change Version** health verification and sandbox/snapshot operations from bot drivers and CoW-only filesystems:

1. **Pure-Python Minecraft SLP Probe (`mc_slp.py`)**: Implement the Minecraft Server List Ping protocol (VarInt framing, Handshake `0x00`, Status Request `0x00`, JSON status, Ping/Pong `0x01`) using only the Python standard library. Works across Minecraft `1.7`–`1.21.11` and `26.x` across all loaders and proxies, regardless of `online-mode`.
2. **5-Check Race-Free Health Gate (`upgrade_health_gate.py`)**: Verify Change Version runs within a bounded timeout (`300..900s`) using five deterministic checks:
   - `startup_log` — container stdout readiness regex (`strict_stdout_only=True`)
   - `local_slp` — pure-Python SLP probe on `127.0.0.1:<game_port>` + version verification
   - `rcon_flush` — RCON `save-all flush` (skipped cleanly when RCON is disabled)
   - `world_nbt` — pure-Python gzipped NBT `level.dat` integrity/DataVersion check (`nbt_reader.py`) + dimension directory smoke check
   - `network_reachability` — optional external tunnel/public IP SLP probe (non-destructive warning if Checks 1–4 passed)
3. **Standard-Filesystem Portability with Opportunistic Reflinks**: Branch exports (`clean_export.py`), Tier-1 snapshots (`tier1_snapshot.py`), and LEC attach (`lec_store.py`) opportunistically use `FICLONE` reflinks where supported and fall back transparently to standard file copies on `ext4`/APFS/NTFS. Legacy optional helpers (`bot_drivers.py`, `btrfs_zfs_driver.py`) remain non-mandatory and are not required for Change Version or Branch Runtimes.

## Consequences

- **Positive**: Change Version and Branch Runtimes work out of the box on any standard filesystem and on `online-mode=true` servers without external bot dependencies.
- **Trade-off**: On non-reflink filesystems (`ext4`, NTFS), staging and Tier-1 snapshots consume full disk space rather than copy-on-write blocks.

## Verified References

- `backend/app/modules/versioning/infrastructure/mc_slp.py`, `nbt_reader.py`
- `backend/app/modules/versioning/application/upgrade_health_gate.py`
- `backend/app/modules/backup/infrastructure/tier1_snapshot.py` (`_try_reflink_file`), `backend/app/modules/versioning/infrastructure/lec_store.py`
