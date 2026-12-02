# ADR-0031: Offline-First Embedded JAR Mod Icons & Persistent Disk Cache (Zero DB Migrations)

**Status**: Accepted (Implemented)  
**Date**: 2026-12-02  
**Author**: Project Owner  

## Context

Mods uploaded locally or installed from CurseForge/Modrinth modpacks often lacked icons in the Mods list when offline or when not linked to a live Modrinth project lookup. Adding remote-only icon fetches would break offline/air-gapped panels, while storing binary icons or icon paths in SQLite would require a new Alembic migration late in the `v0.1.0` stabilization window.

## Decision

Implement an **offline-first, zero-migration mod icon pipeline** (`fdc7f6d`):

1. **Embedded JAR Icon Extraction (`jar_metadata_parser.py`)**: Extract icons directly from mod JAR manifests (`fabric.mod.json`, `quilt.mod.json`, `META-INF/mods.toml`, `META-INF/neoforge.mods.toml`, `pack.png`, etc.) without external network calls.
2. **Persistent Disk Icon Cache (`icon_cache.py`)**: Cache extracted icons on disk keyed by artifact identity and serve them through the existing plugin/branch-plugin routes (`plugins.py`, `branch_plugins.py`) with **zero database schema migrations**.
3. **Custom Icon Drop (`customModIcons.ts`, `ServerModsPage.tsx`)**: Allow operators to drag-and-drop a custom icon onto any mod row in the UI as a subtle client-side override.

## Consequences

- **Positive**: Mod icons render immediately even without internet access, avoid Modrinth API rate limits, and keep the `v0.1.0` database schema floor unchanged (`b1e2100000035`).
- **Trade-off**: Custom drag-and-drop icon overrides stored client-side (`customModIcons.ts`) are browser-local rather than synced across different browsers.

## Verified References

- Commit `fdc7f6d` (`feat(mods): add offline-first JAR icon extraction, disk icon cache, and subtle custom icon drop`)
- `backend/app/modules/plugin/infrastructure/icon_cache.py`, `jar_metadata_parser.py`
- `backend/app/api/v1/routers/plugins.py`, `backend/app/modules/plugin/application/branch_plugins.py`
- `frontend/src/server_manager/utils/customModIcons.ts`, `frontend/src/server_manager/pages/ServerModsPage.tsx`
