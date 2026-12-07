# ADR-0016: Capability-Gated Marketplace

**Status:** Accepted
**Date:** 2026-12-01
**Author:** ONX Manager Maintainers

## Context

Catalogs can mix plugins, mods, and client-only add-ons. Installing the wrong artifact can prevent a server from starting.

## Decision

- Offer plugins only to plugin-capable servers and mods or modpacks only to compatible mod loaders. Reject client-only add-ons from server installation.
- Rank game-compatible releases by loader tier, preferring an exact Minecraft version within a tier. If no game version matches, offer the nearest compatible choice with a warning and exclude releases that target only Minecraft 26.x from fallback on older servers.
- Offer Modrinth pack search and inspection and a shared dual-source picker. Use the Modpack Create Server flow for fleet creation; filter client-only packs and server-inapplicable files. Keep required download failures distinct from unavailable optional files; apply pack MOTD and icon where provided.

## Consequences

- Operators get a compatible default where one is available and can review other releases before choosing.
- Version ranking does not guarantee compatibility among all installed add-ons.

## Planned v0.1.1 Amendment (Wave 2)

Use a compatible default for the selected server and branch, with a deliberate version override; a recommendation is not permission to install an incompatible artifact. Carry the Modpack type and selected branch from browse through detail and install, never through the single-JAR path. Default global pack discovery to **Create Server**; installation on an existing server requires explicitly choosing that target.
