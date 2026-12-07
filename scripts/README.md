# Development & Verification Scripts

Authoritative developer utilities and CI quality gates for ONX Manager.

For end-user installation, use [Getting Started](../docs/getting-started.md). These scripts are for development and verification.

## CI & Verification Gates

See the [Testing Guide](../docs/testing.md#quality-gates) for the six repository gates, scope and workflow coverage. `check-route-contract` compares route and dependency shape, not runtime authorization; see [Repository Contracts](../contracts/README.md).

`scripts/reverify` and `scripts/reverify.ps1` run the six gates, backend tests and frontend checks locally. They do not reproduce the desktop, Docker, or platform CI jobs. `scripts/pre-push-check.sh` is a separate pre-push hygiene check. Shared orchestration consolidation and an offline docs-only PR gate are planned, not implemented.

## Developer & Preflight Utilities

| Script | Platform | Purpose |
|---|---|---|
| `scripts/preflight.sh` | Linux / macOS | [Process inspection and state-changing cleanup](../docs/DEVELOPMENT.md#local-process-preflight) |
| `scripts/preflight.py` | Windows | Windows Python preflight runner with protected PID scanning and ASCII fallback |
| `scripts/bootstrap` | Linux / macOS | Creates `backend/.venv` (Python 3.12), installs dependencies and runs migrations |
| `scripts/start.ps1` | Windows | Developer PowerShell bootstrap helper (`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start.ps1`) |
| `scripts/check` / `check.ps1` | Linux / Windows | Runs lint → typecheck → test |
| `scripts/lint` | Cross-Platform | Runs the Ruff baseline regression gate |
| `scripts/format` | Cross-Platform | Runs `ruff format` |
| `scripts/typecheck` | Cross-Platform | Runs `pyright` |
| `scripts/test` / `test.ps1` | Linux / Windows | Runs `pytest` |
| `scripts/build` | Linux / macOS | Builds the backend Docker image and frontend assets |
| `scripts/release` | Linux / macOS | Builds and tags a release; see the [Versioning Guide](../docs/VERSIONING.md#release) |
