# ADR-0007: Semantic Design Tokens and Shared Shells

**Status:** Accepted
**Date:** 2026-11-04
**Author:** ONX Manager Maintainers

## Context

The web and desktop panel need consistent navigation and appearance without duplicating layouts or baking colors into individual features.

## Decision

- Use semantic CSS tokens with Tailwind primitives. Ship six skins, each with light and dark modes. Drive in-app branding from the active skin; documentation uses a static PNG logo.
- Share navigation and layout through `AppShell` and `ServerShell`. Both mount the operation drawer when it is open.

## Consequences

- A skin can change the appearance without changes to feature components.
- Shared components must consume semantic tokens and preserve contrast across supported skins and modes.
