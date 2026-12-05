# ADR-0014: Content-Addressed Modpack Replacement

**Status:** Accepted
**Date:** 2026-12-02
**Author:** ONX Manager Maintainers

## Context

Related packs reuse many artifacts. Replacing a pack in place can also leave obsolete JARs or managed configuration behind.

## Decision

- Store artifacts by SHA-256 and index SHA-1 and SHA-512 digests so provider manifests can reuse existing blobs. Use an allow-list with 20 named hosts, including redirect-only hosts, and download up to eight artifacts concurrently by default.
- Apply Advanced Mode installs to the active branch. Replace the previous pack’s managed JARs and configuration while preserving world data.

## Consequences

- Repeated installs reuse downloads, and replacement removes files managed by the previous pack.
- Preserving worlds does not make them compatible with a different mod list; review the warning before switching packs.
