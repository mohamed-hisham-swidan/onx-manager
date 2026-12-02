# ADR-0033: Strict Plugins/Mods Marketplace Separation, Version Ranking & Operator UX Naming

**Status**: Accepted (Implemented)  
**Date**: 2026-12-01  
**Author**: Project Owner  

## Context

Minecraft's ecosystem splits sharply between plugin loaders (Paper, Purpur, Spigot, Folia) and mod loaders (Fabric, Forge, NeoForge, Quilt), and Modrinth search results frequently mix client-only addons or label plugins with `project_type: "mod"`. Meanwhile, internal implementation labels (`1-Click Safe Upgrade`, `Versions & Sandboxes`, `P5.5`) leaked into navigation and wizard copy, confusing server operators.

## Decision

Enforce capability-locked addon management and standardize operator-facing product terminology:

1. **Strict Plugins vs. Mods Separation & Client-Only Rejection (`5c3eb04`, `c0f4162`)**: Gate plugin installation to plugin-capable servers and mod/modpack installation to modded loaders, support dual `Plugin · Mod` projects cleanly, and reject client-only addons from server installation.
2. **Deterministic Best-Version Ranking (`version_selector.py`)**: Rank Modrinth versions by (1) exact game version + exact loader, (2) exact game version + nearest compatible parent loader (`purpur -> paper -> spigot -> bukkit`, emitting `loader_fallback`), and (3) closest game version on a compatible loader (emitting non-blocking `version_mismatch`), while always returning the full list for manual override.
3. **Operator-Facing UX Naming (`91c8d7c`)**:
   - Name the Advanced Mode sidebar section and page **`Git & Versioning`** (replacing `Versions & Sandboxes` / `Versions & Testing`).
   - Name the version-change workflow **`Change Version`** (replacing `1-Click Safe Upgrade` / `Safe Upgrades`) across public UI and documentation.

## Consequences

- **Positive**: Prevents operators from accidentally installing incompatible or client-only JARs on production servers, and keeps public UI/docs clear and free of internal phase jargon.
- **Trade-off**: Some internal API paths and component filenames (`SafeUpgradeWizardModal.tsx`, `p55-settings`) retain historical identifiers to preserve backward compatibility within `v0.1.0`.

## Verified References

- Commits `5c3eb04` (`feat(plugins): enrich Modrinth metadata and reject client-only addons`), `c0f4162`, `91c8d7c` (`feat(ui): rename to Git & Versioning, simplify installer/wizard copy, and sync rename cache`)
- `backend/app/modules/plugin/application/services/version_selector.py`
- `frontend/src/components/layout/Sidebar.tsx`, `frontend/src/layouts/ServerShell.tsx`, `frontend/src/server_manager/pages/ServerVersioningPage.tsx`
