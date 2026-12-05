# Development Guide

## Prerequisites

- **Python** 3.12 (exact; 3.13/3.14 are not supported by the installer)
- **Node.js 22 LTS recommended** (use `22.13.0` or later in the 22.x line for tests). Tailwind v4 Oxide requires `>=20` for builds; locked frontend test dependencies require `^20.19.0 || ^22.13.0 || >=24.0.0`.
- **SQLite** — the supported development and deployment database. See [Database Architecture](architecture/DATABASE.md) for PostgreSQL limitations.
- **Git**

The `v0.1.0` installers skip portable Node 22 provisioning whenever they detect system Node `>=18`. They do not replace Node 18, 19, 20.0–20.18, 21, or 23; install a compatible Node version yourself.

## Quick Start (Automated)

The developer bootstrap installs dependencies and applies database migrations. The launcher manages the backend and Vite development processes:

```bash
# One-time setup (Linux / macOS)
./scripts/bootstrap

# Start backend (:8000 --reload) + Vite frontend (:5173 HMR)
source backend/.venv/bin/activate
python launcher.py --dev --profile local

# Windows PowerShell developer helper
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start.ps1
```

`--dev` does not override `ONX_DEPLOYMENT_PROFILE`. Pass `--profile local` for loopback `local_zero_login` on a fresh, passwordless instance; without a configured profile, the backend defaults to `vps`.

### Useful Launcher Options
```bash
python launcher.py --backend-only   # Single-process mode (FastAPI serves built frontend/dist)
python launcher.py --headless       # Run backend in background without spawning a terminal window
python launcher.py --stop           # Stop all running services
python launcher.py --restart        # Clean restart
python launcher.py --status         # Show active processes and port allocation
python launcher.py --logs           # Show aggregated service logs
python launcher.py --self-test      # Validate prerequisites upfront
python launcher.py --ascii          # Force clean ASCII output mode
python launcher.py --swagger        # Open Swagger API documentation
```

## Manual Setup

### Backend

```bash
python3.12 -m venv backend/.venv
source backend/.venv/bin/activate
python -m pip install -r backend/requirements-dev.txt -e backend
mkdir -p backend/data
(cd backend && python -m alembic upgrade head)
```

These commands use the default SQLite database. For a different SQLite path, set `ONX_DATABASE_URL` for both Alembic and the backend. The root `.env.example` uses a container path; do not copy its database URL into a native setup.

### Frontend

```bash
cd frontend
npm ci
npm run dev            # Vite dev server on :5173
```

## Development Loop

```bash
# Terminal 1 — Backend (auto-reload on file change)
source backend/.venv/bin/activate
cd backend
ONX_DEPLOYMENT_PROFILE=local python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --loop asyncio

# Terminal 2 — Frontend (HMR on file change; run from the repository root)
cd frontend && npm run dev
```

### Local Process Preflight

Use `scripts/preflight.sh` on Linux to inspect panel processes and clean up stale
project-owned duplicates. The Windows helper `scripts/start.ps1` runs
`scripts/preflight.py` before handing off to the launcher. Normal preflight
preserves healthy services; force cleanup is for an intentional stop or restart.

Launcher port preference is `ONX_BACKEND_PORT`, legacy `MCS_BACKEND_PORT`, then
`backend_port` in `.onx/config.json`, then `8000`. If the launcher selects a
fallback port, it records the active port in `.onx/backend.port` and passes it
to Vite. Standalone Vite reads `ONX_BACKEND_PORT` or defaults to `8000`.

### Runtime Reconciliation and Legacy Cleanup

Docker is the only normal Minecraft runtime; see the
[software support matrix](architecture/ARCHITECTURE.md#software-support).
`POST /api/v1/servers/reconcile` requires `admin` or `owner` (`server:write` / `admin:full`)
and reconciles tracked server and branch runtimes. It also checks for legacy
orphans (including `tmux` sessions and Minecraft processes). The default
`project_owned` scope checks ownership before cleanup, using the `ONX_MANAGED`
marker (or legacy `MCS_MANAGED`) or the configured server data directory.
Treat `mcs-*` names, `MCS_*` environment variables, and `system_wide` as legacy
cleanup and compatibility mechanisms. `system_wide` removes the project-ownership
restriction and can affect unrelated workloads; do not use it for normal
operation.

## Available Scripts

Run these scripts with the backend virtual environment active. Install
`backend/requirements-dev.txt` for the local Python checks.

| Script | Command | Purpose |
|---|---|---|
| `scripts/bootstrap` | — | Install deps, create venv, run migrations |
| `scripts/lint` | `python3 scripts/check-ruff-baseline` | Python linting against ruff baseline |
| `scripts/format` | `ruff format .` | Python code formatting |
| `scripts/typecheck` | `pyright` | Python type checking |
| `scripts/test` | `python -m pytest` | Run Python test suite |
| `scripts/build` | `docker build` + `npm run build` | Build the backend Docker image and frontend assets |
| `scripts/release` | `./scripts/release v0.1.0` | Build artifacts, optionally push a Docker image, then create and push an annotated Git tag; see [Versioning](VERSIONING.md) |
| `scripts/check` | `scripts/lint`, `scripts/typecheck`, `scripts/test` | Local backend check; not the full set of CI gates |

### Script Conventions

- Every script manages its own working directory (root or `backend/` as needed; e.g. `cd "$(dirname "$0")/.."` or `cd "$(dirname "$0")/../backend"`)
- All are executable (`chmod +x`)
- Follow `set -euo pipefail`

See the [Testing Guide](testing.md#quality-gates) for the six repository gate
scripts and platform test/build commands.

## Frontend Commands

```bash
npm run dev          # Vite dev server (:5173, proxies /api and /ws to active backend port, default :8000)
npm run build        # tsc && vite build
npm run preview      # Vite preview
npm run test         # Vitest run
npm run test:watch   # Vitest watch
npm run lint         # ESLint src/
npm run typecheck    # tsc --noEmit
```

## Database Migrations

```bash
cd backend

# Create a new migration
alembic revision --autogenerate -m "description"

# Apply all pending
alembic upgrade head

# Rollback one step
alembic downgrade -1

# View history
alembic history
```

See [Database docs](architecture/DATABASE.md) for full schema reference.

## Testing

```bash
./scripts/test -q
(cd frontend && npm run test:watch)
```

See the [Testing Guide](testing.md) for test commands, isolation, and CI quality gates.

## Docker Development

For a panel-only build, run `docker compose up --build` from the root. To run Minecraft servers with the panel containerized, follow the [DooD deployment guide](DEPLOYMENT.md#option-2-docker-compose-with-dood) for the persistent `.env` setting and the Docker socket warning.

## Module Structure

The 10 layered bounded contexts organize domain code, application handlers, and infrastructure adapters. Three flat support modules provide event storage, shared primitives, and storage adapters. See the [architecture module map](architecture/ARCHITECTURE.md#repository--layered-architecture).

## Debugging Tips

- **Database lock errors**: Run `scripts/preflight.sh` to kill stale processes
- **WebSocket not connecting**: Vite proxies `/ws` to `ONX_BACKEND_PORT`, defaulting to `8000`. If running Vite manually with a launcher-selected fallback port, set `ONX_BACKEND_PORT` to the active port from `.onx/backend.port`.
- **Migration conflicts**: `alembic merge` to resolve branch points
- **401 on API calls**: Check auth store — tokens expire after 15 minutes; refresh is automatic but requires a valid refresh token
- **FastAPI auto-docs**: Open `http://127.0.0.1:<port>/docs` on the active backend port (default `8000`). With debug off, docs are served only to direct loopback requests on the `local` profile and return `404` on the `vps` profile or for non-loopback requests. Forwarding headers such as `X-Forwarded-For`, `Forwarded`, or `X-Real-IP` disqualify a request from direct-loopback access even if the reported client IP is loopback. Debug enables docs regardless of profile or client; keep it off on exposed deployments. See the [access and first-run matrix](DEPLOYMENT.md#access-and-first-run-matrix).

## Cross-References

- [Architecture](architecture/ARCHITECTURE.md) — system context, core patterns, bounded contexts
- [Database](architecture/DATABASE.md) — schema design, migrations, query patterns
- [Frontend](architecture/FRONTEND.md) — React app structure, state management, WS integration
- [API docs](API.md) — REST endpoints, WebSocket protocol, error codes
- [Provisioning](architecture/PROVISIONING.md) — server creation flow, JAR validation, supported types
