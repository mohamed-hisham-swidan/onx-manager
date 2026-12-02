# ADR-0030: Modrinth/CurseForge Modpack CAS Secondary Hash Index, Lenient JSONC & Clean Replacement

**Status**: Accepted (Implemented)  
**Date**: 2026-12-02  
**Author**: Project Owner  

## Context

Installing large `.mrpack` (Modrinth) and CurseForge modpack archives exposed four real-world operational problems:
1. Re-downloading hundreds of mods sequentially was slow and could not deduplicate artifacts already cached under SHA-256 when manifests supplied SHA-1 or SHA-512 hashes.
2. Third-party modpack config overrides frequently contain JSONC syntax (comments, trailing commas) or NUL bytes and occasionally trigger false-positive secret-scanner blocks.
3. Installing a new modpack onto a server that already had a previous modpack left stale JARs and configs behind, causing loader crashes.
4. In Advanced Mode, modpack installs needed to target the active working branch rather than mutating `main` directly or leaving stale sandbox exports.

## Decision

Harden and accelerate the modpack installation pipeline across `backend/app/modules/versioning/`:

1. **CAS Secondary Hash Index & 8-Way Concurrent Downloads (`2994397`)**: Add a secondary hash index in `artifact_cas.py` (mapping SHA-1/SHA-512 lookups to SHA-256 CAS blobs), 8-way bounded concurrent downloads against the 19-host `download_allowlist.py`, and non-blocking CAS I/O.
2. **Lenient JSONC Parsing & Safe Override Handling (`7ff2c7f`, `e699a42`)**: Parse third-party modpack configs using `jsonc.py` (stripping comments/trailing commas and sanitizing NUL bytes) and skip secret-flagged third-party override files with an explicit warning rather than aborting the entire install.
3. **Branch-Scoped Advanced Installs (`5a5a309`)**: Scope Advanced Mode modpack installs to the active branch, re-export stale sandboxes, and sync live refresh metadata.
4. **Clean Modpack-over-Modpack Replacement (`b6ce621`, `9249b2f`)**: Cleanly replace previous modpack JARs and managed configs in both Simple and Advanced modes, surface an explicit world-safety warning in `ModpackInstallWizardModal.tsx`, allow explicit live-root overwrite for `server.jar`, and exclude `modpack_install` rows from Change Version banners.

## Consequences

- **Positive**: Dramatically faster repeat/overlapping modpack installs, higher real-world compatibility with community packs, and zero leftover-JAR crashes when switching modpacks.
- **Trade-off**: Switching modpacks replaces previous modpack JARs and configs while preserving world data; operators are warned in the wizard when worlds may be incompatible with a different mod list.

## Verified References

- Commits `2994397`, `7ff2c7f`, `5a5a309`, `9249b2f`, `b6ce621`, `e699a42`
- `backend/app/modules/versioning/infrastructure/artifact_cas.py`, `curseforge_adapter.py`, `modpack_parser.py`, `download_allowlist.py`, `jsonc.py`
- `backend/app/api/v1/routers/modpacks_upgrades.py`, `frontend/src/server_manager/components/p55/ModpackInstallWizardModal.tsx`
