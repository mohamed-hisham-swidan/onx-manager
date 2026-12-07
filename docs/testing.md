# Testing Guide

## Test Suites Overview

| Layer | Framework | Tracked Test Files | Location | Run Command |
|---|---|---|---|---|
| Backend (unit + integration + lifecycle) | `pytest` + `pytest-asyncio` | **62 `test_*.py` files** across 9 suites | `backend/tests/` | `cd backend && pytest` |
| Frontend (component + unit) | Vitest + `jsdom` | **136 `*.test.ts(x)` files** across 10 directories | `frontend/src/**/*.test.*` | `cd frontend && npm test` |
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
repository root. The checkout also supports running `python -m pytest` from the root via `pytest.ini`.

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

Shared fixtures and helpers live in `backend/tests/` alongside these suites:

| Suite | Files |
|---|---:|
| [`auth/`](../backend/tests/auth/) | 6 |
| [`backups/`](../backend/tests/backups/) | 3 |
| [`core/`](../backend/tests/core/) | 7 |
| [`exposure/`](../backend/tests/exposure/) | 5 |
| [`files/`](../backend/tests/files/) | 4 |
| [`plugins/`](../backend/tests/plugins/) | 6 |
| [`realtime/`](../backend/tests/realtime/) | 2 |
| [`servers/`](../backend/tests/servers/) | 12 |
| [`versioning/`](../backend/tests/versioning/) | 17 |
| **Total** | **62** |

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

The current suite is not fully hermetic: the normalized MRPack API test can reach the real Modrinth client through the parser even when other paths use `fake_modrinth`. Inject `fake_modrinth` at the parser/provider boundary in new isolated tests and fail on unexpected external HTTP. Keep deliberate provider integration in separate opt-in checks. Wave 3 will close the existing fixture gap and replace real retry sleeps with controlled clocks or event barriers where timing is not the contract.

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

Disconnect test WebSocket clients before restoring clocks or network stubs so heartbeat intervals are cleared. The current Vitest config applies jsdom and DOM setup globally; Wave 3 will give pure cases a Node environment with **no DOM setup**, leaving browser-behavior cases in jsdom. Timing samples show environment overhead and some slow UI cases, not evidence of a global teardown hang.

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

# Syntax-check the files listed by the desktop lint script
cd desktop && npm run lint
```

Use a cancellable watchdog or clear the timeout in `finally` when waiting for a subprocess event. The current SIGABRT fixture has an uncleared watchdog; the case passed in isolation during the audit, so the watchdog and a historical timeout do not establish a production crash-handler failure.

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

The [Linux](../.github/workflows/ci-linux.yml) and [Windows](../.github/workflows/ci-windows.yml) workflows run the six repository gates plus backend, frontend, and desktop checks on eligible pushes and non-draft PRs to `master`. The [macOS](../.github/workflows/ci-macos.yml) and [Docker](../.github/workflows/ci-docker.yml) workflows also exclude changes limited to Markdown and `docs/` paths for push/PR events. There is **no current docs-only PR check**. Wave 3 will add a lightweight offline `scripts/check-docs-sync` gate that runs on docs-only PRs (tracked relative links and anchors, ADR index consistency, and durable facts derived from source), not a runtime build or external link crawl.

Run each gate with `python` and the backend development environment active.

1. **DB Compatibility Floor** (`scripts/check-db-revision`): checks that the migration graph has exactly one head and that it equals the release floor (`b1e2100000035`); it neither opens a deployed database nor runs migrations.
2. **Route/Permission Contract** (`scripts/check-route-contract`): compares the live FastAPI route inventory and dependency shape with [`contracts/permissions.yaml`](../contracts/permissions.yaml): 219 entries (218 HTTP method/path pairs and one WebSocket). The four docs entries are `not-applicable-public` in the contract, but [middleware still controls access](DEVELOPMENT.md#debugging-tips). Ten entries lack a recognized declarative permission dependency; some check account/scope inline. This gate does not verify handler or WebSocket authorization behavior. See [Repository Contracts](../contracts/README.md).
3. **Ruff Baseline Gate** (`scripts/check-ruff-baseline`): zero new violations beyond the tracked baseline (`backend/ruff-baseline.json`).
4. **Version Propagation** (`scripts/check-version-propagation`): checks that the backend `pyproject.toml`, frontend `package.json`, and live settings API response agree.
5. **PowerShell UTF-8 BOM** (`scripts/check-ps1-bom`): checks all five tracked `.ps1` files for a UTF-8 BOM.
6. **Stray DB Check** (`scripts/check-stray-db`): detects SQLite database and sidecar files directly in the repository root or backend root.

CI test & build jobs:
- **Backend**: two Linux and Windows shards split versioning from other domains; macOS runs selected `not docker` smoke cases.
- **Frontend**: Linux and Windows run typecheck, lint, tests and build; macOS builds the frontend but does not run the full frontend checks. CI selects Node major 20, not a pinned minor; see the [development prerequisites](DEVELOPMENT.md#prerequisites) for the exact locked range.
- **Desktop**: platform CI runs `npm test`; the release workflow lints and tests before packaging Linux and Windows. macOS has an optional unsigned build, not a signed release or proof of native parity.
- **Docker**: checks base and DooD Compose configuration, builds the backend image and checks the Docker CLI/image contents; it does not prove an end-to-end authenticated panel or managed sibling runtime.

### Local / Advisory Checks

- **Pyright** (`cd backend && pyright` or `./scripts/typecheck`): **advisory / local only** — not run in CI workflows and does not block merges.
- **Coverage** (`pytest --cov=app`): optional locally and not enforced by CI.

The current local, pre-push, reverify and CI entry points overlap but do not run identical checks. Wave 3 will consolidate shared orchestration while preserving platform-specific adapters. Python checks use the existing [requirements-based setup](DEVELOPMENT.md#backend).

Run these from the repository root:

```bash
./scripts/check  # Backend lint, typecheck, and tests; not all six CI gate scripts
(cd frontend && npm run typecheck && npm run lint && npm test && npm run build)
(cd desktop && npm run lint && npm test)
```

See [Development Guide](DEVELOPMENT.md) for the complete development workflow.
