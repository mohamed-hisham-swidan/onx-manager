# ADR-0014: Content-Addressed Modpack Replacement

**Status:** Accepted
**Date:** 2026-12-02
**Author:** ONX Manager Maintainers

## Context

Related packs reuse many artifacts. Replacing a pack in place can also leave obsolete JARs or managed configuration behind.

## Decision

- Store artifacts by SHA-256 and index SHA-1 and SHA-512 digests so provider manifests can reuse existing blobs. Use an allow-list with 20 named hosts, including redirect-only hosts, and download up to eight artifacts concurrently by default.
- Bound each download using the manifest size or the response’s `Content-Length`: allow one second per 40 KiB, with a 5-minute floor and a 30-minute ceiling. Unknown-size transfers use the ceiling. Mirrors and retries share the 30-minute ceiling; connection and idle-read limits remain 15 and 30 seconds.
- Apply Advanced Mode installs to the active branch. Replace the previous pack’s managed JARs and configuration while preserving world data.
- Treat Minecraft version, loader family and loader build as distinct inputs. Do not carry the source loader build across game-version or loader changes. Resolve required server artifacts before declaring an install ready; missing optional or client-only content is not equivalent to missing required server content.

## Consequences

- Repeated installs reuse downloads, and replacement removes files managed by the previous pack.
- Preserving worlds does not make them compatible with a different mod list; review the warning before switching packs.

## Saved, Deployed and Live State

Show saved `main` revision, deployed lockfile/runtime and live edits (including SFTP) separately. Preview the source, preserved and deleted files, and conflicts before apply, deploy or conversion; require an explicit resolution for divergent edits. A Git merge does not deploy, and a live edit does not silently become a saved revision. Keep runtime world state separate from branch materializations; recovery proof follows [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md).

Selecting a Modrinth version downloads its archive for inspection before installation. The wizard shows the pack icon when available and reports archive and mod-file transfers separately. If a download fails, retry reuses verified files already in the cache.
