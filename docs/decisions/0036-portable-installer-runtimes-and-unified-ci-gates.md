# ADR-0036: Portable Installer Runtimes (`uv`/Node 22/`cloudflared`) & 4 Unified CI Gates

**Status**: Accepted (Implemented)  
**Date**: 2026-11-30  
**Author**: Project Owner  

## Context

Fresh VPS and desktop machines frequently lack exact Python 3.12 ([ADR-0020](0020-installer-python-312-pin.md)), Node.js 22 LTS for frontend SPA builds, or `cloudflared` for tunnel exposure — forcing manual prerequisite installation and causing environment-specific failures. Meanwhile, 7 fragmented GitHub Actions workflows duplicated setup steps and left Windows/macOS coverage uneven.

## Decision

Auto-provision isolated portable runtimes in the native installers and unify CI into four platform gates:

1. **Portable Installer Runtimes (`install.sh`, `install.ps1`)**:
   - Provision isolated Python 3.12 via `uv` into `backend/.venv`.
   - Auto-provision portable **Node.js 22 LTS** when missing to build `frontend/dist` (`6a51661`).
   - Auto-provision portable **`cloudflared`** and resolve `.runtime` binaries automatically for Cloudflare Tunnels (`e2900e0`).
   - Support faster PowerShell 5.1 installation and optional `-InstallDocker` setup on Windows (`2656cb4`).
2. **4 Unified Platform CI Gates (`b3b9b27`, `4432ac9`, `28db0d8`)**: Consolidate `.github/workflows/` into four platform-aligned workflows with automatic push/PR triggers:
   - `ci-linux.yml` — full backend/frontend/desktop suites + all 6 repo quality gates (`check-version-propagation`, `check-db-revision`, `check-ruff-baseline`, `check-route-contract`, `check-ps1-bom`, `check-stray-db`)
   - `ci-windows.yml` — sharded Windows backend/frontend/desktop suites with POSIX test guards
   - `ci-macos.yml` — macOS smoke/compatibility gate
   - `ci-docker.yml` — Docker image build & runtime smoke verification

## Consequences

- **Positive**: One-command installation on clean Linux, macOS, and Windows machines with deterministic tool versions, and consistent cross-platform CI enforcement on every push and PR.
- **Trade-off**: First-time installation downloads portable runtime archives when system equivalents are absent.

## Verified References

- Commits `3b7f373`, `b3b9b27`, `4432ac9`, `6a51661`, `2656cb4`, `e2900e0`, `28db0d8`
- `install.sh`, `install.ps1`, `backend/app/modules/exposure/infrastructure/cloudflared.py`
- `.github/workflows/ci-linux.yml`, `.github/workflows/ci-windows.yml`, `.github/workflows/ci-macos.yml`, `.github/workflows/ci-docker.yml`
