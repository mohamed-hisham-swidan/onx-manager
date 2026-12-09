# Development & Verification Scripts

Authoritative developer utilities and CI quality gates for ONX Manager.

For end-user installation, use [Getting Started](../docs/getting-started.md). These scripts are for development and verification.

## CI & Verification Gates

Use `./scripts/check-docs-sync` to verify tracked Markdown links/anchors, ADR parity and source facts without a virtualenv or network access. Run `python3 scripts/test_check_docs_sync.py` for the checker fixtures. See the [Testing Guide](../docs/testing.md#quality-gates) for repository and platform checks.

`scripts/reverify` and `scripts/reverify.ps1` run the same repository gates and dependency parity check as Linux and Windows CI, followed by local backend tests and frontend checks. They do not reproduce the desktop, Docker, or platform CI jobs. `scripts/pre-push-check.sh` is a separate pre-push hygiene check.

With the backend environment active, `python3 scripts/repo-checks.py` defaults to `invariants`. Run `./scripts/check-compose-ingress` separately where Docker Compose is installed.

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
