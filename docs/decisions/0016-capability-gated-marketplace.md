# ADR-0016: Capability-Gated Marketplace

**Status:** Accepted
**Date:** 2026-12-01
**Author:** ONX Manager Maintainers

## Context

Catalogs can mix plugins, mods, and client-only add-ons. Installing the wrong artifact can prevent a server from starting.

## Decision

- Offer plugins only to plugin-capable servers and mods or modpacks only to compatible mod loaders. Reject client-only add-ons from server installation.
- Rank game-compatible releases by loader tier, preferring an exact Minecraft version within a tier. If no game version matches, offer the nearest compatible choice with a warning and exclude releases that target only Minecraft 26.x from fallback on older servers.

## Consequences

- Operators get a compatible default where one is available and can review other releases before choosing.
- Version ranking does not guarantee compatibility among all installed add-ons.
