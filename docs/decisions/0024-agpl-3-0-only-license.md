# ADR-0024: License Migration to GNU AGPL-3.0-only

**Status**: Accepted (Implemented)  
**Date**: 2026-11-30  
**Author**: Project Owner  

## Context

ONX Manager is a self-hosted web and desktop control panel for Minecraft servers. Under permissive licenses such as Apache-2.0, hosted SaaS or commercial game-hosting providers could modify and run ONX Manager over a network without contributing improvements back to the community.

## Decision

Switch the project license across the repository and all package manifests to **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)**:

1. Replace the root `LICENSE` file with the full GNU AGPL-3.0 text.
2. Declare `"license": "AGPL-3.0-only"` in `package.json`, `frontend/package.json`, `desktop/package.json`, and `license = { text = "AGPL-3.0-only" }` in `backend/pyproject.toml`.
3. Reflect `GNU AGPL-3.0-only` across `README.md`, `backend/app/main.py` OpenAPI metadata, and project governance/specification docs.

## Consequences

- **Positive**: Networked/hosted derivative services running modified ONX Manager builds must make their corresponding source code available under AGPL-3.0-only.
- **Trade-off**: Downstream commercial integrators that cannot adopt copyleft licenses must either comply with AGPL-3.0-only or seek a separate licensing arrangement with the copyright holder.

## Verified References

- Commit `1ba4145` (`chore(license): switch project license to GNU AGPL-3.0-only`)
- `LICENSE`, `package.json`, `frontend/package.json`, `desktop/package.json`, `backend/pyproject.toml`, `backend/app/main.py`
