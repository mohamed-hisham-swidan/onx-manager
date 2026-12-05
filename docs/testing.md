# Testing Guide

## Test Suites Overview

| Layer | Framework | Tracked Test Files | Location | Run Command |
|---|---|---|---|---|
| Backend (unit + integration + lifecycle) | `pytest` + `pytest-asyncio` | **52 `test_*.py` files** across 9 suites | `backend/tests/` | `cd backend && pytest` |
| Frontend (component + unit) | Vitest + `jsdom` | **129 `*.test.ts(x)` files** across 10 directories | `frontend/src/**/*.test.*` | `cd frontend && npm test` |
| Desktop (Electron wrapper) | `node --test` | **5 `*.test.mjs` files** | `desktop/src/test/*.test.mjs` | `cd desktop && npm test` |

> Backend lint is enforced as a **Ruff baseline regression gate** — new violations fail CI while the pre-existing baseline remains tracked in `backend/ruff-baseline.json` (see `scripts/check-ruff-baseline`).

---

## Backend Testing

### Framework & Configuration

- **pytest** with `pytest-asyncio` for async test support (`backend/pyproject.toml`)
- `asyncio_mode = "auto"` and `asyncio_default_fixture_loop_scope = "function"` — async test functions run automatically without needing `@pytest.mark.asyncio`
- `testpaths = ["tests"]`
- Markers: `docker`, `no_isolated_db`, `allow_real_signals`
- Optional local coverage: `pytest-cov`

Install `backend/requirements-dev.txt` and the editable backend package in the
virtual environment before running these commands. Run each example from the
repository root.

```bash
# Run all backend tests
cd backend && pytest

# Run with coverage report (local)
cd backend && pytest --cov=app

# Run a single suite (e.g. auth, servers, versioning)
cd backend && pytest tests/auth/

# Run a specific test file
cd backend && pytest tests/auth/test_login.py

# Run tests matching a keyword
cd backend && pytest -k "websocket"

# Run with verbose output
cd backend && pytest -v
```

### Test Structure

The 52 tracked `test_*.py` files are split across these suites. Shared
fixtures and helpers in `backend/tests/` are not part of the count.

| Suite | Files |
|---|---:|
| [`auth/`](../backend/tests/auth/) | 6 |
| [`backups/`](../backend/tests/backups/) | 3 |
| [`core/`](../backend/tests/core/) | 7 |
| [`exposure/`](../backend/tests/exposure/) | 5 |
| [`files/`](../backend/tests/files/) | 4 |
| [`plugins/`](../backend/tests/plugins/) | 5 |
| [`realtime/`](../backend/tests/realtime/) | 2 |
| [`servers/`](../backend/tests/servers/) | 9 |
| [`versioning/`](../backend/tests/versioning/) | 11 |
| **Total** | **52** |

```
backend/tests/
├── conftest.py                    # Shared fixtures: command_bus, query_bus, event_bus, MockHandler, DB isolation
├── helpers.py                     # Shared test helpers
├── auth/                          # Auth, JWT, RBAC, invites, rate limiting, setup
│   ├── test_api_keys.py
│   ├── test_invites.py
│   ├── test_login.py
│   ├── test_rate_limit.py
│   ├── test_rbac.py
│   └── test_setup.py
├── backups/                       # Backup creation, restore, S3
│   ├── test_backups.py
│   ├── test_restore.py
│   └── test_s3.py
├── core/                          # Allowlist, bootstrap token, cleanup, health, launcher, migrations, resource budget
│   ├── test_allowlist.py
│   ├── test_bootstrap_token.py
│   ├── test_cleanup.py
│   ├── test_health.py
│   ├── test_launcher.py
│   ├── test_migrations.py
│   └── test_resource_budget.py
├── exposure/                      # Playit.gg, Cloudflare Tunnel, UPnP, panel exposure
│   ├── test_cloudflared.py
│   ├── test_panel_exposure.py
│   ├── test_playit.py
│   ├── test_server_exposure.py
│   └── test_upnp.py
├── files/                         # File browser, branch files, logs, path security
│   ├── test_branch_files.py
│   ├── test_files.py
│   ├── test_logs.py
│   └── test_security.py
├── plugins/                       # Plugin lifecycle, Modrinth, JAR validation, icons, version selector
│   ├── test_jar_validation.py
│   ├── test_mod_icons.py
│   ├── test_modrinth.py
│   ├── test_plugins.py
│   └── test_version_selector.py
├── realtime/                      # Tracked operations and WebSocket protocol
│   ├── test_operations.py
│   └── test_websocket.py
├── servers/                       # Server lifecycle, Docker, RCON, metrics, import, schedules, signals
│   ├── test_console_rcon.py
│   ├── test_console_reattach.py
│   ├── test_docker.py
│   ├── test_import.py
│   ├── test_lifecycle.py
│   ├── test_metrics.py
│   ├── test_ownership_reconciliation.py
│   ├── test_schedules.py
│   └── test_signal_detection.py
└── versioning/                    # GitOps branches, commits, merge, GitHub sync, upgrades, rollback, sandbox
```

### How to Write Tests

Tests follow Arrange–Act–Assert. Use the shared fixtures in
`backend/tests/conftest.py` for command, query, and event buses. For a worked
example of registering a handler and exercising the bus, see
[`test_cleanup.py`](../backend/tests/core/test_cleanup.py).

### Mocking Strategy

- **MockHandler** (`backend/tests/conftest.py`) — an async callable that records calls and optionally raises errors
- **InMemoryIdempotencyStore** — replaces the DB-backed store in unit tests
- **httpx.AsyncClient** — used for API endpoint tests with ASGI transport
- Infrastructure providers are mocked at their interface boundaries — unit tests avoid calling real Docker daemons or host filesystem mutations outside isolated temp directories

The default autouse fixtures copy a template SQLite database for each test
and isolate server data in a temporary directory. Tests marked `no_isolated_db`
manage their own engine and database; use a temporary database, never the live
panel database.

---

## Frontend Testing

### Framework & Configuration

- **Vitest** with **jsdom** environment
- **@testing-library/react** for component rendering and interaction
- Vitest config: `frontend/vitest.config.ts`
- Use Node.js `^20.19.0`, `^22.13.0`, or `>=24.0.0` for the locked jsdom test dependencies; Node.js 22 LTS is recommended.

The test configuration sets `TZ=Africa/Cairo` so timezone-sensitive date
formatting and local-date assertions use a deterministic timezone rather
than the host's default.

```typescript
// frontend/vitest.config.ts
export default defineConfig({
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
    },
  },
  test: {
    globals: true,
    environment: "jsdom",
    include: ["src/**/*.test.ts", "src/**/*.test.tsx"],
    setupFiles: ["src/test-setup.ts"],
    env: {
      TZ: "Africa/Cairo",
    },
    testTimeout: 30000,
  },
});
```

```bash
# Run all frontend tests
cd frontend && npm test

# Run with watch mode
cd frontend && npm run test:watch

# Run a specific test file
cd frontend && npx vitest run src/stores/authStore.test.ts
```

### Test Structure

129 test files organized across 10 directories under `frontend/src/`:

```
frontend/src/
├── server_manager/                # 80 test files (pages, components, console, dashboard, backups, files)
│   ├── components/
│   │   ├── HostResourceBudgetBar.test.tsx
│   │   └── ManageBranchesModal.test.tsx
│   └── ...
├── components/                    # 15 test files (guards, layout, ui, brand, WebSocketManager, ErrorBoundary)
│   ├── guards/AuthGuard.test.tsx
│   ├── layout/Sidebar.test.tsx
│   ├── layout/TopBar.test.tsx
│   ├── ui/ConfirmDialog.test.tsx
│   ├── ErrorBoundary.test.tsx
│   └── WebSocketManager.test.tsx
├── tokens/                        # 9 test files (contrast, skinValidator, accessibilityMotion, paletteRatchet, etc.)
├── hooks/                         # 5 test files (useAuthPermissions, useDeploymentProfile, useWebSocket, etc.)
├── operations/                    # 5 test files (operationStore, OperationDrawer, OperationStepper, etc.)
├── stores/                        # 5 test files (activityStore, attentionAckStore, authStore, uiStore, wsStore)
├── pages/                         # 4 test files (InvitePage, LoginPage, RegisterPage, SetupPage)
├── websocket/                     # 3 test files (channels.test.ts, client.test.ts, handler.test.ts)
├── layouts/                       # 2 test files (AppShell.test.tsx, ServerShell.test.tsx)
└── services/                      # 1 test file (api.test.ts)
```

### How to Write Tests

Use `@testing-library/react` to render components and query visible elements by
role or accessible name. Use `@testing-library/user-event` for interactions
and assert the resulting UI or callback behavior. See the tracked tests under
`frontend/src/components/guards/` for examples.

### Mocking Strategy

- **localStorage mock** — configured in `src/test-setup.ts` for auth store tests
- **matchMedia mock** — configured in `src/test-setup.ts` for dark mode detection
- **fetch/WebSocket** — mocked in service and websocket tests; actual connections are never made
- **TanStack Query** — wrapped in `QueryClientProvider` with a fresh `QueryClient` for each test
- **Zustand stores** — tested directly; stores are reset between tests via `beforeEach`

---

## Desktop Testing

Desktop tests use Node's built-in test runner (`node --test`) against the 5 test files in `desktop/src/test/`:

```
desktop/src/test/
├── backendManager.test.mjs
├── connectionsStore.test.mjs
├── contextMenu.test.mjs
├── ensureElectron.test.mjs
└── securityAndLifecycle.test.mjs
```

```bash
# Run desktop unit tests
cd desktop && npm test

# Syntax-check all desktop source and test files (node --check)
cd desktop && npm run lint
```

---

## Test Commands Reference

| Command | Scope |
|---|---|
| `./scripts/test` | All backend tests |
| `cd backend && pytest` | All backend tests |
| `cd backend && pytest -k "pattern"` | Filtered backend tests |
| `cd frontend && npm test` | All frontend tests |
| `cd frontend && npm run test:watch` | Frontend watch mode |
| `cd desktop && npm test` | All desktop tests |
| `cd desktop && npm run lint` | Desktop syntax check (`node --check`) |

## Quality Gates

The [Linux CI workflow](../.github/workflows/ci-linux.yml) runs six repository
gate scripts and backend, frontend, and desktop checks on eligible pushes
and non-draft pull requests targeting `master`. Changes limited to Markdown
files and paths under `docs/` do not trigger CI for either event.
Run each script with `python` and the backend development environment active.

1. **DB Compatibility Floor** (`scripts/check-db-revision`): checks that the migration graph has exactly one head and that it equals the release floor (`b1e2100000035`); it neither opens a deployed database nor runs migrations.
2. **Route/Permission Contract** (`scripts/check-route-contract`): compares the live FastAPI route table with [`contracts/permissions.yaml`](../contracts/permissions.yaml): 219 entries (218 HTTP method/path pairs and one WebSocket). The four docs entries are `not-applicable-public` in the contract, but [middleware still controls access](DEVELOPMENT.md#debugging-tips). Ten entries are `missing`: the gate expects an authentication dependency without a recognized permission dependency. Authorization may be checked inline; this gate does not inspect handler bodies or verify the WebSocket authorization implementation.
3. **Ruff Baseline Gate** (`scripts/check-ruff-baseline`): zero new violations beyond the tracked baseline (`backend/ruff-baseline.json`).
4. **Version Propagation** (`scripts/check-version-propagation`): checks that the backend `pyproject.toml`, frontend `package.json`, and live settings API response agree.
5. **PowerShell UTF-8 BOM** (`scripts/check-ps1-bom`): checks all five tracked `.ps1` files for a UTF-8 BOM.
6. **Stray DB Check** (`scripts/check-stray-db`): detects SQLite database and sidecar files directly in the repository root or backend root.

CI test & build jobs:
- **Backend**: `pytest -q --tb=short --durations=10 -o faulthandler_timeout=120` (sharded across Linux CI)
- **Frontend**: `npm run typecheck && npm run lint && npm test && npm run build`
- **Desktop**: `npm test` (in `ci-linux.yml`; `release-desktop.yml` also runs `npm run lint`)

### Local / Advisory Checks

- **Pyright** (`cd backend && pyright` or `./scripts/typecheck`): **advisory / local only** — not run in CI workflows and does not block merges.
- **Coverage** (`pytest --cov=app`): optional locally and not enforced by CI.

Run these from the repository root:

```bash
./scripts/check  # Backend lint, typecheck, and tests; not all six CI gate scripts
(cd frontend && npm run typecheck && npm run lint && npm test && npm run build)
(cd desktop && npm run lint && npm test)
```

See [Development Guide](DEVELOPMENT.md) for the complete development workflow.
