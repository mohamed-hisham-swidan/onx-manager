# Frontend Architecture

## Tech Stack

| Layer | Choice |
|---|---|
| Framework | React 19 |
| Language | TypeScript 5 (strict mode) |
| Build tool | Vite 5 |
| Styling | TailwindCSS 4 (via `@tailwindcss/vite` plugin) |
| Server state | TanStack Query 5 |
| Global state | Zustand 5 |
| Routing | React Router v7 |
| Forms | Native React controlled components |
| Charts | Custom components (Sparkline) — no chart library |
| Testing | Vitest + jsdom + @testing-library/react |

UI primitives are raw Tailwind components — shadcn/ui is not used (intentional decision to avoid dependency overhead). See `frontend/package.json` for exact versions.

## Project Structure

```
frontend/src/
├── App.tsx                      # Router + providers + WS manager
├── main.tsx                     # Entry point + pre-paint theme stamping
├── index.css                    # Tailwind imports + skin tokens
├── test-setup.ts                # Vitest setup (jsdom, mocks)
├── components/
│   ├── layout/
│   │   ├── Sidebar.tsx          # Navigation drawer
│   │   └── TopBar.tsx           # Top bar (theme toggle, auth)
│   ├── guards/
│   │   ├── AuthGuard.tsx          # Route protection → /login
│   │   ├── RequirePermission.tsx  # Permission-gated routes
│   │   └── SystemStatusGuard.tsx  # Redirects uninitialized instances → /setup, blocks guest routes
│   ├── ui/                       # Shared primitives (Button, Modal, States, …)
│   ├── brand/                    # Splash screen and brand marks
│   ├── auth/                     # Auth form pieces
│   ├── CodeEditor.tsx
│   ├── ErrorBoundary.tsx        # Error boundary with retry
│   ├── Skeleton.tsx             # Loading skeletons + table skeleton
│   └── WebSocketManager.tsx     # WS lifecycle + cache bridge
├── layouts/
│   ├── AppShell.tsx             # Global shell (sidebar + top bar)
│   └── ServerShell.tsx          # Per-server shell
├── server_manager/
│   ├── types.ts                 # Server-specific types
│   ├── hooks/                   # Server-specific hooks
│   ├── components/              # Server-specific components (dashboard, console, files, backups, …)
│   └── pages/                   # Feature pages
│       ├── DashboardPage.tsx
│       ├── ServersPage.tsx
│       ├── CreateServerPage.tsx
│       ├── ImportServerPage.tsx
│       ├── ServerDetailPage.tsx
│       ├── ServerFilesPage.tsx
│       ├── ServerModsPage.tsx
│       ├── ServerVersioningPage.tsx    # Branches, commits, test runs, tags
│       ├── ServerActivityPage.tsx      # Server activity feed
│       ├── ServerSettingsPage.tsx      # Per-server settings & deletion
│       ├── ServerExposurePage.tsx      # Network tunnels & exposure (Playit/Cloudflare)
│       ├── BackupListPage.tsx
│       ├── PluginListPage.tsx
│       ├── PluginMarketplacePage.tsx   # Modrinth marketplace
│       ├── PluginDetailPage.tsx        # Description / Versions / Compatibility
│       ├── SettingsPage.tsx
│       └── ApiKeysPage.tsx
├── pages/
│   ├── LoginPage.tsx
│   ├── RegisterPage.tsx
│   ├── SetupPage.tsx             # First-run Owner bootstrap wizard
│   ├── InvitePage.tsx            # Token-based registration (/invite/:token)
│   └── NotFoundPage.tsx          # 404 catch-all
├── stores/
│   ├── authStore.ts             # Browser session metadata and permissions
│   ├── uiStore.ts               # Theme + skin/accent/corner/density + sidebar state
│   ├── wsStore.ts               # WebSocket connection state
│   └── …                        # activity, last-used server, marketplace source, provision progress, toasts
├── operations/
│   ├── stores/operationStore.ts # Multi-step operation state
│   ├── components/
│   └── types.ts
├── hooks/
│   ├── useWebSocket.ts          # WS client + handler lifecycle
│   ├── useAuthPermissions.ts    # Permission helpers for the UI
│   ├── useBodyScrollLock.ts
│   └── useDeploymentProfile.ts
├── tokens/
│   ├── storageKeys.ts           # Theme/Skin/Accent/Corner types + storage keys
│   ├── skinValidator.ts         # Custom skin JSON validator
│   └── *.test.ts                # contrast / neutrality / ratchet checks
├── services/
│   ├── api.ts                   # Typed fetch client for /api/v1/*
│   └── queryClient.ts           # TanStack Query client + query keys
├── websocket/
│   ├── types.ts                 # Message protocol types + enums
│   ├── client.ts                # WS connection with auto-reconnect
│   ├── handler.ts               # Message routing + cache updates
│   └── channels.ts              # Channel subscription manager
└── types/
    └── index.ts                 # Shared API response types
```

## State Management

Three layers, each with a distinct responsibility:

### TanStack Query — Server Data

Server state is cached in TanStack Query. Shared query keys are defined in `frontend/src/services/queryClient.ts`:

```typescript
queryKeys = {
  servers: {
    all: ["servers"],
    list: () => ["servers", "list"],
    detail: (id, branch?) => branch && branch !== "main" ? ["servers", "detail", id, branch] : ["servers", "detail", id],
  },
  backups: { all: ["backups"], list: (serverId?, tier?) => ["backups", "list", serverId, tier] },
  plugins: { all: ["plugins"], list: (serverId, branch?) => ["plugins", "list", serverId, branch ?? "main"] },
  auth:    { me: ["auth", "me"], apiKeys: ["auth", "api-keys"] },
  users:   { all: ["users"], list: () => ["users", "list"], detail: (id) => ["users", "detail", id] },
  monitoring: { metrics: (serverId?, branch?) => branch && branch !== "main"
    ? ["monitoring", "metrics", serverId, branch]
    : ["monitoring", "metrics", serverId] },
  console: { history: (serverId) => ["console", "history", serverId] },
  settings: { all: ["settings"] },
}
```

Default options: `staleTime: 10s`, `retry: 1`, `refetchOnWindowFocus: false`.

### Zustand — Client-Only State

Zustand stores expose selectors so components can subscribe to the state they use:

- **`authStore`** holds browser session metadata and authorization state. Host-only HttpOnly cookies hold the credentials, not `localStorage`.
- **`uiStore`** (`frontend/src/stores/uiStore.ts`) — Mode, six skins (12 base palettes), accent, corners and shell state. Appearance preferences persist as `onx_theme`, `onx_skin`, `onx_accent` and `onx_corner_style`; density is composition guidance, not a stored setting. The inline HTML initializer writes dark on first visit before the TypeScript initializer runs; account for it when adding CSP. See [skin initialization](../design/SKINS.md#pre-paint-initialization-flicker-prevention).
- **`wsStore`** (`frontend/src/stores/wsStore.ts`) — WebSocket `connectionState` and `connected` boolean.
- **`activityStore`** (`frontend/src/stores/activityStore.ts`) — Server activity stream and notification logs.
- **`lastUsedServerStore`** (`frontend/src/stores/lastUsedServerStore.ts`) — Remembers the active server context for marketplace searches and versioning.
- **`marketplaceSourceStore`** (`frontend/src/stores/marketplaceSourceStore.ts`) — Selection between Modrinth marketplace and local addon upload views.
- **`consoleUiStore`** (`frontend/src/stores/consoleUiStore.ts`) — Retains per-scope console UI state across navigation, including filters, command history, follow mode, timestamp format, and the clear position.
- **`provisionProgressStore`** (`frontend/src/stores/provisionProgressStore.ts`) — Live stage and percentage tracking during server provisioning.
- **`toastStore`** (`frontend/src/stores/toastStore.ts`) — Global toast notifications queue.
- **`operationStore`** (`frontend/src/operations/stores/operationStore.ts`) — Multi-step operation state and step progress tracking.

### Forms

Forms use controlled React inputs and submit through the API client, often via TanStack Query mutations.

## Key Pages & Routes

| Route | Page Component | Description |
|---|---|---|
| `/setup` | `SetupPage` | First-run Owner bootstrap for JWT-mode instances |
| `/login` | `LoginPage` | Username or email and password; posts the identifier as `username` |
| `/register` | `RegisterPage` | Open self-registration as a viewer in `LOCAL`; disabled in `GLOBAL` |
| `/invite/:token` | `InvitePage` | Invitation-token registration |
| `/` (index) | `AppShell` → `DashboardPage` | Overview cards (total/online/offline), recent servers, alerts |
| `/servers` | `AppShell` → `ServersPage` | Server list table, inline create, start/stop/delete |
| `/servers/create` | `AppShell` → `CreateServerPage` | Server creation, including a dedicated Modpack path |
| `/servers/import` | `AppShell` → `ImportServerPage` | Import a ZIP into a Simple server |
| `/servers/:serverId` | `ServerShell` → `ServerDetailPage` | Server overview, console, live metrics, action buttons |
| `/servers/:serverId/console` | `ServerShell` → `ServerDetailPage` | Same page as the server index, with an explicit Console permission guard |
| `/servers/:serverId/files` | `ServerShell` → `ServerFilesPage` | File browser (list/content/edit/delete/upload/mkdir) |
| `/servers/:serverId/network` | `ServerShell` → `ServerExposurePage` | Network tunnels & port exposure (Playit/Cloudflare) |
| `/servers/:serverId/mods` | `ServerShell` → `ServerModsPage` | Mod management |
| `/servers/:serverId/plugins` | `ServerShell` → `PluginListPage` | Plugin management |
| `/servers/:serverId/versioning` | `ServerShell` → `ServerVersioningPage` | Branching, Git graph, isolated test runs, tags |
| `/servers/:serverId/activity` | `ServerShell` → `ServerActivityPage` | Per-server activity feed |
| `/servers/:serverId/settings` | `ServerShell` → `ServerSettingsPage` | Per-server settings & deletion |
| `/backups` | `AppShell` → `BackupListPage` | Backup table, create/restore/schedule |
| `/plugins` | `AppShell` → `PluginListPage` | Global plugin view, install/enable/disable |
| `/plugins/marketplace` | `AppShell` → `PluginMarketplacePage` | Modrinth catalog: Plugins, Mods, and Modpacks |
| `/plugins/marketplace/:projectId` | `AppShell` → `PluginDetailPage` | Project details, JAR installation, and Create Server handoff for Modpacks (`ModpackVersionModal`) |
| `/marketplace` | `AppShell` → `PluginMarketplacePage` | Alias for `/plugins/marketplace` |
| `/marketplace/:projectId` | `AppShell` → `PluginDetailPage` | Alias for `/plugins/marketplace/:projectId` |
| `/servers/:serverId/{mods,plugins}/marketplace` | `ServerShell` → `PluginMarketplacePage` | Type-locked scoped catalog; requires add-on management |
| `/servers/:serverId/{mods,plugins}/marketplace/:projectId` | `ServerShell` → `PluginDetailPage` | Scoped detail admits viewers; scoped recommendation APIs can still require management |
| `/settings` | `AppShell` → `SettingsPage` | Global application settings, access mode, invitations |
| `/settings/users/new` | `AppShell` → `SettingsPage` → `AddUserPage` | Add user account (two-column `AccountAccessForm` sub-page) |
| `/settings/users/invite` | `AppShell` → `SettingsPage` → `InviteUserPage` | Create user invitation; one-time link/token reveal shown in place |
| `/settings/users/:userId/edit` | `AppShell` → `SettingsPage` → `EditUserPage` | Edit user account access, profile fields, and active status |
| `/settings/api-keys` | `AppShell` → `ApiKeysPage` | API key management |
| `/settings?tab=update` | `SettingsPage` → `UpdateSection` | Native update status and preview for Owners and Administrators; `/update` redirects here |
| `/info` | `AppShell` → `InfoPage` | Panel version, runtime profile, and links to community support, source code, and documentation |
| `*` | `AppShell` → `NotFoundPage` | 404 catch-all error page |

`SystemStatusGuard` checks `GET /api/v1/setup/status` for guest and protected routes. In JWT mode, it sends uninitialized instances to `/setup` and redirects `/setup` to `/login` once initialized. In `local_zero_login` mode, it redirects `/setup` and `/login` to `/`. The invitation page verifies its own token.

`AuthGuard` admits eligible Local Owner requests or recovers a browser session before redirecting to `/login`. Backend authorization remains independent of `RequirePermission`. Successful remote bootstrap sends the operator to Login without issuing a session.

`ServerShell` resolves URL or persisted branch context for Advanced servers. Scoped Marketplace preserves branch and product type. A Logs-only viewer can open logs without general Files access.

Exposure controls can prompt for Owner credentials when the backend returns `403 PASSWORD_REQUIRED_FOR_EXPOSURE`.

For token-based setup, see [where to retrieve the setup token](../DEPLOYMENT.md#one-time-setup-token), including the Compose service name.

### UI Conventions

- **Loading**: Skeleton components and route-specific spinner/status states coexist.
- **Empty**: Helpful message + suggested action (`EmptyState` in `components/ui/States.tsx`)
- **Error**: Error message + retry button (`ErrorBoundary.tsx`)
- **Mutations**: Toast on success/failure (via TanStack Query callbacks)
- **Routine confirmations**: `<InlineConfirmButton>` changes to **Sure?** on the first click and executes on the second. Use it for Stop, add-on Uninstall, and backup schedule deletion.
- **Lifecycle wizards**: Change Version and Install Modpack share `LifecycleWizardModal` on top of `<Modal>`. `<ModpackSourcePicker>` is shared by Install Modpack and Create Server for Modrinth browsing and local archive drops.
- **Add-on uploads**: Use **Upload .jar** or drop files anywhere in the window while the Mods or Plugins page is active. On supported servers, dropping a modpack archive opens the install wizard for review.
- **Server deletion**: Deleting a server removes its live data. Existing backups and saved world snapshots are kept unless explicitly selected for deletion.
- **Cache storage**: Backups shows the combined loader and modpack cache footprint for panel administrators. Open **Settings → Modpacks & Cache** for loader usage and cleanup.
- **Git history**: Expand a snapshot in **Snapshots & Rollback** to compare changes and find its actions. The header and main branch card show the same deployed revision rather than the newest saved commit.
- **Responsive**: Fleet and contextual server navigation replace one another. Desktop fleet navigation resizes, but the current `AppShell` custom property can leave the main inset stale; mobile has an off-canvas sidebar.
- **Theme**: See the stored preferences and first-paint behavior above.

### Unified Console

Live and branch targets share `ServerConsole`. **Clear** advances the visible-log boundary without deleting history; **Show All Logs** restores it. **Copy** and **Download** use the active filters on the current stream.

The [Console layout](../design/TEMPLATES.md#2-server-console--live-overview-template) stays available for unprovisioned, stopped, starting, running and crashed branches. Before provisioning, the left toolbar’s **Data Template** selector shares state with the header’s **Start** action. Choose **Fresh World** or a saved template. A provisioned branch resumes its existing data.

Branch polling scopes **Runtime Info**, status and chart samples to the selected branch. CPU and RAM can appear during startup; TPS and online players depend on RCON after readiness. Uptime comes from the branch runtime, not the metrics series. Reconnect and backfill merge overlapping log lines. Auto-scroll follows the bottom only while the reader is following the stream; reading earlier output should not jump on every update.

## WebSocket Integration

### Architecture

```mermaid
flowchart TB
    HOOK["useWebSocket() hook"] --> CLIENT["WSClient<br/>connection · reconnect · ping · message queue"]
    CLIENT --> HANDLER["WSHandler<br/>message routing · state sync · cache bridge"]
    HANDLER --> MANAGER["WebSocketManager<br/>TanStack Query bridge"]
```

The manager connects for JWT-authenticated or eligible local zero-login sessions and subscribes to active channels.

### Client (`frontend/src/websocket/client.ts`)

- Requests a fresh opaque ticket from `/api/v1/ws/ticket` before each `/ws` connection. The one-use ticket expires after 30 seconds and travels in the subprotocol offer, not the URL.
- Auto-reconnect with exponential backoff: base 1s, max 30s, max 10 retries
- 30-second ping interval for keepalive
- Expiry, revocation and transport loss end the current socket. Reconnect uses current browser authority and a new ticket.
- Message queue flushes on reconnect
- Channel subscriptions automatically re-sent on reconnect
- Binary type set to `arraybuffer` for binary frame support

On reconnect or foreground recovery, refetch operation status through REST. WebSocket progress is not a completion or replay guarantee. See [ADR-0022](../decisions/0022-cookie-sessions-csrf-and-ws-tickets.md).

### Message Protocol

See the [API WebSocket protocol](../API.md#websocket-protocol) for wire formats and channel authorization. The `state` and single-sample `metrics` serializer formats are not emitted on the live wire; the server uses `event` and `metrics_batch`. `console` carries server or test output lines; `exec_input` sends input to either target and returns `exec_result` on success. `exec_resize_ack` echoes the dimensions from `exec_resize`; it does not confirm an actual PTY resize.

### Cache Bridge

`WebSocketManager` (`frontend/src/components/WebSocketManager.tsx`) maps WS cache update keys to TanStack Query keys:

```typescript
"servers:list"      → ["servers", "list"]
"server:{id}"       → ["servers", "detail", id]
"backups:list"      → ["backups", "list"]
"plugins:list"      → ["plugins", "list"]
"metrics:{id}"      → ["monitoring", "metrics", id]
"metrics_batch:{id}" → ["monitoring", "metrics", id]
```

Invalidation events are derived from domain event types: `ServerCreated`/`ServerDeleted` invalidates the server list; `ServerStarted`/`ServerStopped` invalidates the specific server detail; `Backup*` events invalidate backups; `Plugin*` events invalidate plugins.

### Channel Manager (`frontend/src/websocket/channels.ts`)

- Valid prefix list (`VALID_CHANNEL_PREFIXES`): `server`, `test`, `backup`, `plugin`, `monitoring`, `metrics`, `auth`, `user`, `provision`, `operation` (matches backend `validate_channel` and authorization sets)
- Max 50 simultaneous channels
- Channel format: `<prefix>:<id>` or `<prefix>:*`; resource streams also use suffixes such as `server:<id>:console`
- Wildcard, server, backup, plugin, and monitoring helpers for type checking (`isMonitoringChannel` covers both `monitoring:` and `metrics:`)

## API Client

`frontend/src/services/api.ts` — `createApiClient` returns a typed fetch wrapper with:

- Same-origin requests use cookies and send the intent header for CSRF protection.
- Session refresh on eligible 401s is coordinated within and across tabs; browser code does not inject bearer credentials.
- Structured error handling: `ApiError` with status, code, message, detail
- Covers the REST surface under `/api/v1/*` across auth, servers, backups, plugins, monitoring, users, settings, software catalog, and schedules

### Metrics snapshots

The REST metrics endpoint returns newest-first samples. Consumers that also handle WebSocket updates should select the latest point by timestamp rather than by array position.

During `starting`, show live CPU and RAM without treating those metrics as readiness. The backend decides readiness using the [current Docker boot’s log cutoff](ARCHITECTURE.md#docker-only-runtime-hardening-and-reconciliation).

## Build Commands

```bash
npm run dev          # Vite dev server (port 5173, proxies /api and /ws to :8000)
npm run build        # tsc && vite build
npm run preview      # Vite preview server
npm run test         # Vitest run
npm run test:watch   # Vitest watch mode
npm run lint         # ESLint on src/
npm run typecheck    # tsc --noEmit
```

### Vite Proxy Configuration

In development, the Vite config proxies the following to `localhost:8000`:
- `/api` → HTTP
- `/ws` → WebSocket
- `/health`, `/docs`, `/openapi.json` → HTTP

Production builds use `window.location.host` for API and WS URLs.

## Testing

See the [testing guide](../testing.md) for frontend test commands and coverage. Test infrastructure:
- `vitest.config.ts` — jsdom environment, `@/` path alias, globals enabled, `TZ: 'Africa/Cairo'`
- `test-setup.ts` — jsdom, localStorage mock, matchMedia mock
- Testing libraries: `@testing-library/react`, `@testing-library/user-event`, `@testing-library/jest-dom`

`npm run typecheck` (`tsc --noEmit`) and `npm run lint` (`eslint src/`) enforce zero errors across the codebase.

### CI

Frontend checks in `.github/workflows/ci-linux.yml` run on eligible pushes to
`master` and non-draft pull requests targeting `master`. Docs-only changes
(Markdown files and paths under `docs/`) do not trigger CI for either event.
The job gates on `npm run typecheck`, `npm run lint`, `npm test`, and `npm run build`.

Key test areas: `authStore`, `uiStore`, `api.ts`, `wsStore`, `AuthGuard`, `LoginPage`, `Sidebar`, `TopBar`, `AppShell`, `WebSocketManager`, `ServersPage`, `DashboardPage`.

### Version display source

The application version shown in `SettingsPage` (`{settings.app_name ?? "onx-manager"} {settings.version}`)
is read from `GET /api/v1/settings` (`version` field), which the backend
resolves via `get_app_version()` from `backend/pyproject.toml`. The `frontend/package.json` version is build metadata only; see the [versioning guide](../VERSIONING.md).

## Cross-References

- [Architecture](ARCHITECTURE.md) — system context, backend module map, and [software support](ARCHITECTURE.md#software-support)
- [API docs](../API.md) — REST endpoints and WebSocket protocol reference
- [World Rehearsal ADR](../decisions/0020-opt-in-world-rehearsal-and-chunk-error-scanning.md) — scope of chunk-conversion evidence in Advanced Mode test sandboxes
- [Development guide](../DEVELOPMENT.md) — full setup instructions
