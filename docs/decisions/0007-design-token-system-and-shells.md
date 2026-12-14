# ADR-0007: Semantic Design Tokens and Shared Shells

**Status:** Accepted
**Date:** 2026-11-04
**Author:** ONX Manager Maintainers

## Context

The web and desktop panel need consistent navigation and appearance without duplicating layouts or baking colors into individual features.

## Decision

- Use semantic CSS tokens with Tailwind primitives. Ship six skins, each with light and dark modes. Drive in-app branding from the active skin; documentation uses a static PNG logo.
- Share navigation and layout through `AppShell` and `ServerShell`. Both open the centered on-demand `OperationDetailsModal` rather than a persistent side drawer.
- Adapt the shell to its available container width and filter navigation by role; backend authorization remains authoritative. Hydrate operation status on return rather than depending on a mounted drawer or uninterrupted stream. Keep routine destructive confirmation inline and surface wizard conflicts before apply.

## Consequences

- A skin can change the appearance without changes to feature components.
- Shared components must consume semantic tokens and preserve contrast across supported skins and modes.
