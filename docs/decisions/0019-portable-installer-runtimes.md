# ADR-0019: Portable Installer Runtimes

**Status:** Accepted
**Date:** 2026-11-30
**Author:** ONX Manager Maintainers

## Context

Native installations should not depend on users picking a Python version with compatible wheels or manually installing tools that can be provisioned locally.

## Decision

- Pin installers and the launcher to Python 3.12. Use `uv` to provision an isolated environment in native installs; package metadata remains `requires-python = ">=3.12"`.
- Provision portable Node 22 by default when a suitable Node runtime is missing. Provision `cloudflared` on a best-effort basis when needed for tunnel support.
- Provide the native CLI install path with single-line progress and retry transient Windows Defender lock contention. Installer runtime provisioning is distinct from desktop connection supervision and game runtime support.

## Consequences

- The installed panel does not depend on a system-wide Python version change.
- First-time setup may download runtimes. If automatic `cloudflared` provisioning fails, install it before using Cloudflare tunnels.

Use the documented, qualified platform and upgrade paths; portable dependencies do not imply arbitrary host or Electron support. Remote profiles follow the scheduled trust policy in [ADR-0018](0018-electron-desktop-shell-and-supervision.md).
