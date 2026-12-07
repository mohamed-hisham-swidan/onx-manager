# Security Architecture

Authentication, authorization, audit, data protection, rate limiting, and session management. See the [permission contract](../../contracts/permissions.yaml) for route mappings and role definitions.

Unless labeled as a target, this guide describes the current `v0.1.0`-based checkout. The `v0.1.1` targets are accepted, not shipped.

---

## Authentication

### JWT RS256 (Asymmetric)

The backend signs JWTs with an RSA private key; the public key verifies them.

| Property | Value |
|---|---|
| Algorithm | RS256 |
| Key size | 2048-bit RSA |
| Key generation | Generated on first boot if absent, then persisted to `config/jwt_private_key.pem` with `0600` permissions |
| Key sources | `ONX_JWT_PRIVATE_KEY` (inline PEM) or `ONX_JWT_PRIVATE_KEY_PATH` (file), else the default `config/jwt_private_key.pem` |
| Permission check | `ensure_private_key_permissions()` fails closed on insecure mode bits unless `allow_insecure_keys` is explicitly enabled |
| External keys | `set_private_key()` / `set_public_key()` for loading PEM files in-process |

The generated key is written through a temporary file in the same directory,
`chmod 0600` on POSIX, and atomically replaced, so restarts reuse the same
signing key instead of silently rotating it. Key material is never logged.

**Design rationale:** Signing and verification run in the same backend process today. RS256 still separates the signing key from the public verification material published via JWKS, so clients that need to verify tokens do not need a shared secret. This is not an isolation boundary within the backend process.

### Token Format

| Token | TTL | Storage | Notes |
|---|---|---|---|
| Access token | 15 minutes | Persisted in the frontend `authStore` (localStorage key `onx_auth`) | Short-lived, stateless |
| Refresh token | 7 days | Returned in the login body and stored in the frontend `authStore`; DB keeps `token_hash`, `expires_at`, `is_revoked`, and `revoked_at` | Individually revocable, rotated on use |

Both browser tokens are accessible to JavaScript in the panel origin. No HttpOnly cookie is used; XSS can expose either token.

### Refresh Token Rotation

- Opaque 48-byte random tokens stored as SHA-256 hash in the database
- Each refresh operation revokes the old token and issues a new one
- Logout revokes only the matching refresh row for the authenticated user; it does not revoke access JWTs or follow successors.
- Refresh without a valid token returns HTTP 401
- Each replacement has a new seven-day expiry; there is no session family, absolute cap or family-level reuse detection.

### API Keys

- Generation prefix: `mcs_` (`generate_api_key()` in `backend/app/core/security.py`)
- Authentication accepts `onx_` and `mcs_` today. D18 schedules an `onx_`-only cutover in Wave 1, without API-key prefix compatibility.
- Storage: SHA-256 hash via `hash_api_key()` (`backend/app/core/security.py`) — **unsalted** (not currently salted or peppered)
- Display: Shown once at creation, never retrievable afterward

### Documentation & metrics exposure

The four documentation paths are public contract entries. Runtime visibility is a separate check:

- `/docs`, `/docs/oauth2-redirect`, `/redoc`, and `/openapi.json` return **404**
  when `debug` is off **and** either `ONX_DEPLOYMENT_PROFILE=vps` or the request
  is not a direct loopback caller. Otherwise they pass through without auth.
- `/metrics` bypasses auth only for direct loopback callers. Non-loopback
  callers must authenticate and hold `owner` or `admin`; anyone else gets
  `403 PERMISSION_DENIED`. A direct loopback request is one whose socket address
  is loopback and which carries no proxy forwarding headers
  (`backend/app/api/v1/middleware/auth.py`).
- The bundled Compose Nginx proxy on port 80 independently blocks `/docs`, `/docs/oauth2-redirect`, `/redoc`, `/openapi.json`, and `/metrics`. Compose publishes direct backend port `8000` on `0.0.0.0` by default, so these proxy rules do not protect direct requests. Firewall the backend port or publish it on loopback only to prevent remote requests from bypassing Nginx.

### Login Flow

```
1. Client sends `username` or `email` plus password to `/api/v1/auth/login`. A nonempty `username` wins; the chosen identifier is looked up as a username before email. The web UI posts `username` even for email input.
2. Server validates credentials (Argon2id password verification)
3. Server generates access token (RS256, 15 min TTL)
4. Server generates opaque refresh token, stores SHA-256 hash in DB
5. Returns access + refresh tokens in the response body for browser storage.
6. Client uses access token for API calls (Authorization: Bearer <token>)
7. On expiration, client calls /auth/refresh sending the refresh token in the JSON body
8. Server rotates refresh token, issues new access token
```

---

## Authorization

### Model: RBAC + ABAC Hybrid (enforced)

Authorization uses Role-Based Access Control (RBAC v2) over global instance
permissions plus Attribute-Based Access Control for server-scoped resources,
enforced directly in the request path through FastAPI dependencies and live
database-backed authorization checks (`backend/app/core/authorization.py`).

**Enforcement points** (all defined in `backend/app/api/deps.py`):

1. `require_permission(...)` checks effective global permissions with an `admin:full` bypass.
2. `require_server_permission(...)` resolves `server_id` (conflicting values return `400`) and checks live roles, memberships, `owner_id`, capability denials and all-server assignment. Instance Owner/Admin authority takes precedence for valid server actions. For other callers, capability denials take precedence; a global Viewer remains read-only even if listed as `owner_id`. A non-viewer who owns that server can outrank a per-server Viewer membership. Missing or inaccessible servers may return `404`. See [ADR-0012](../decisions/0012-rbac-v2-and-http-ws-authorization.md).
3. `require_owner()` checks the real Instance Owner in a database-resolved context. In the non-database compatibility path, the `owner` role or canonical `global:*` (legacy `global.*` accepted) can satisfy the guard; `admin:full` alone cannot.

Login and refresh compute global permissions from the assigned role and capability denials. Request-time checks resolve live authorization rather than treating JWT role claims as sufficient.

The [route contract](../../contracts/permissions.yaml) tracks 219 live routes (218 HTTP method/path pairs and one WebSocket). It includes four app-level docs endpoints marked `not-applicable-public`; the runtime visibility gate above still applies.

> **Ten contract routes marked `missing`.** These use `get_current_user` rather than a declarative route-level permission dependency:
>
> - **Self-service and account reads:**
>   `POST /api/v1/auth/logout` (revokes a supplied matching refresh token), `GET /api/v1/auth/me`
>   (own profile), `GET /api/v1/auth/api-keys` (filters strictly to the caller's
>   own non-revoked keys), and `GET /api/v1/users/{user_id}` (in-handler check
>   allows only `owner`/`admin` or self, returning `403` otherwise).
> - **Server-scoped filtered collection & aggregate reads (in-handler RBAC v2 filtering):**
>   `GET /api/v1/servers` (filtered via `accessible_server_ids_for_user`),
>   `GET /api/v1/backups` (`backups.view` check + per-server filtering),
>   `GET /api/v1/monitoring/alerts` (`view` check + per-server filtering),
>   `GET /api/v1/health/dashboard` (filtered via `accessible_server_ids_for_user`),
>   and `GET /api/v1/schedules` (global jobs restricted to `owner`/`admin`;
>   server-scoped jobs filtered by `backups.view`).
> - **Role-checked host read:**
>   `GET /api/v1/monitoring/host-resources` (in-handler check restricts access to
>   `owner`, `admin`, or `server_admin`; `viewer` receives `403`).

### Server-scoped files & the sensitive-file guard

Mutating Files API routes (`PUT /content`, `DELETE`, `POST /upload`, `POST /mkdir`,
`PUT /live-state/content`) gate on `require_server_permission("server.{id}.files")`.
Read routes (`GET` list, `GET /content`, `GET /download`, `GET /live-state`,
`GET /live-state/content`) gate on `require_files_read_permission()`, which
requires `server.{id}.files.read` by default and accepts `server.{id}.files.logs`
when `?scope=logs` is requested (so `viewer` server members can inspect logs
without reading arbitrary server files). Application secret files (`.env` and
`.env.*`) are protected via `SENSITIVE_FILENAMES` / `_assert_not_sensitive` in
`backend/app/api/v1/routers/files.py` (case-insensitive match returning `403`).
Standard server configuration files (`server.properties`, `eula.txt`) are
editable by authorized server managers.

### Permission Strings

Named permissions in the contract and live guards include both global capabilities and names mapped to scoped checks. Possessing a general read claim does not grant access to arbitrary server targets.

| Permission | Purpose |
|---|---|
| `server:read`, `server:write`, `server:start`, `server:stop`, `server:delete`, `server:create` | Server visibility and lifecycle. The contract declares `server:start` and `server:stop`, but the start, stop, and restart routes use `server.{id}.power`. Creating a server sets its `owner_id`. |
| `backup:read`, `backup:create`, `backup:restore`, `backup:delete` | Backup reads and mutations; backup resource guards scope these to the owning server |
| `plugin:read`, `plugin:install`, `plugin:manage` | The contract declares `plugin:install`, but server plugin installation uses `server.{id}.plugins`. Top-level marketplace routes list `plugin:manage`; the runtime also admits `admin:full` and `server_admin` with server access (membership, ownership, or all-server assignment) unless the latter has the `plugins` capability denied. |
| `user:read`, `user:write`, `user:delete` | Read and manage user accounts; `user:write` also covers invitations and API key management |
| `settings:read`, `settings:write` | Read and change settings. Schedule create/delete use `settings:write` in the contract; the runtime guard permits admin/Owner or `backups` access to the target server. Schedule reads use inline scope filtering. |
| `exposure.credentials.manage`, `exposure.global.stop`, `exposure.panel.manage` | Manage agent credentials, stop exposures globally, or manage panel exposure; credential changes also have Owner guards |
| `server:version:read`, `server:version:commit` | Versioning reads and writes, scoped where a server is targeted |
| `server:test:execute`, `server:test:configure` | Run isolated tests and configure verification |
| `server:version:branch:protect`, `server:version:branch:bypass_protection` | Configure or bypass branch protection |
| `server:history:read`, `server.versioning.manage` | Read server history and manage versioning or mode conversion |
| `admin:full` | Instance-wide administrative authority; not the same as Owner-only authority |
| `global:*` | Canonical Owner wildcard (legacy `global.*` is accepted in compatibility checks) |

Server-scoped permission nodes (checked by `require_server_permission`):

| Node | Description |
|---|---|
| `server.{id}.view`, `server.{id}.write`, `server.{id}.power` | Server reads, configuration writes, and lifecycle actions |
| `server.{id}.console`, `server.{id}.console.view` | Send commands and read console output, respectively |
| `server.{id}.files`, `server.{id}.files.read`, `server.{id}.files.logs` | File management, file reads, and log reads |
| `server.{id}.settings`, `server.{id}.players` | Per-server settings and player access |
| `server.{id}.backup`, `server.{id}.backups`, `server.{id}.backups.view` | Backup checks and scoped backup reads |
| `server.{id}.plugins`, `server.{id}.plugins.view` | Plugin management and reads |
| `server.{id}.exposure`, `server.{id}.exposure.view` | Exposure management and reads |
| `server.{id}.versioning`, `server.{id}.versioning.view` | Versioning management and reads |

### Role Definitions

Global instance roles (defined in `contracts/permissions.yaml` and
`backend/app/core/authorization.py`):

| Role | Permissions | Typical User |
|---|---|---|
| `owner` | `admin:full`, `global:*` (granted at bootstrap) | The single instance Owner |
| `admin` | `admin:full` (unrestricted, except Owner-only guards) | System administration |
| `server_admin` | `server:read`, `backup:read`, `plugin:read`, `server:version:read` + server-scoped management on assigned/owned servers (subject to `denied_permissions` capability toggles) | Day-to-day server management |
| `viewer` | `server:read`, `backup:read`, `plugin:read`, `server:version:read` + read-only access on assigned/owned servers (subject to `denied_permissions` capability toggles) | Read-only monitoring |

Server-scoped membership roles (granted via `server_memberships` /
invitations; `SERVER_ROLE_PERMISSIONS` in `backend/app/api/deps.py`):

| Role | Permission nodes |
|---|---|
| `admin` | `server.{id}.*` (all) |
| `server_admin` | `server.{id}.view\|write\|power\|console\|console.view\|files\|files.read\|files.logs\|backup\|backups\|backups.view\|players\|settings\|plugins\|plugins.view\|exposure\|exposure.view\|versioning\|versioning.view` |
| `dev` *(legacy alias)* | Same as `server_admin` |
| `viewer` | `server.{id}.view\|players\|console.view\|files.logs\|backups.view\|plugins.view\|exposure.view\|versioning.view` |

Instance admins and Owners have fleet access; server ownership is one way of establishing a server assignment, not an instance-level bypass.

### RBAC v2 per-user overrides

- **`users.denied_permissions`** (JSON list) subtracts capability keys from a
  role's effective permissions. Valid keys live in
  `VALID_CAPABILITY_KEYS` in `backend/app/core/authorization.py`; denials are applied
  by `PermissionEvaluator` when tokens are issued and by live authorization.
- **`users.all_servers_access`** grants a user access to every server without
  requiring a `server_memberships` row, subject to their role (`viewer` remains
  read-only).
- Invitations carry the same controls — `server_ids_json`,
  `denied_permissions_json`, and `all_servers_access` — so multi-server and
  overridden access is provisioned at registration.
- Legacy `dev` resolves to `server_admin`. Legacy `member` resolves to `server_admin` only with an administrative server membership or server ownership in the live context; otherwise it resolves to `viewer`.

### Access mode & invitations

JWT-mode instances need first-run Owner setup before guests can use protected routes. A loopback-only `local_zero_login` instance instead provisions its local Owner without a password. The public `GET /api/v1/setup/status` reports the current mode.

- **`LOCAL`**, the default for local loopback: `POST /api/v1/users` permits self-registration as `viewer`.
- **`GLOBAL`**, the default for an explicitly selected `vps` profile or non-loopback binds: self-registration returns `403`; users register with `POST /api/v1/invites/accept` and an invitation token.

See the [access and first-run matrix](../DEPLOYMENT.md#access-and-first-run-matrix). `GLOBAL` is an access mode, unrelated to the `global:*` privilege or legacy `global.*` spelling. `PUT /api/v1/setup/access-mode` requires Owner authority.
Invitation tokens are stored as SHA-256 hashes (`invitations.token_hash`);
lifecycle status is `ACTIVE` / `USED` / `REVOKED` / `EXPIRED`.

### Local zero-login & exposure gate

When the `local` profile is bound to loopback and no Owner password is set, setup status reports `local_zero_login`. The HTTP middleware and WebSocket endpoint only grant local auto-auth when the instance is uninitialized or in `LOCAL` access mode and the request is strictly loopback:

- the client socket address is a loopback IP literal (`127.0.0.0/8` or `::1`);
- none of the checked forwarding headers are present (`X-Forwarded-For`, `Forwarded`, `X-Real-IP`, `CF-Connecting-IP`, `True-Client-IP`, `X-Client-IP`);
- a supplied nonblank `Host` must target loopback (DNS-rebinding defense).

The resolver also denies a configured Owner password or known enabled panel exposure. It does not validate the browser's `Origin`, treats a missing/blank `Host` as acceptable, and tolerates an operational error querying exposure state. CORS is not an authorization check for ambient local access or WebSocket upgrades. Product-managed exposure and non-loopback bind setting changes require a local Owner password (`403 PASSWORD_REQUIRED_FOR_EXPOSURE`); this does not police external proxies, firewall changes or independently started listeners. See [ADR-0013](../decisions/0013-local-zero-login-and-exposure-gate.md) for the D12 target.

### One-time setup token

Fresh installations require a one-time token for `/api/v1/setup/bootstrap` unless the panel is in the `local` profile and bound only to loopback. It expires after 30 minutes by default (configurable, minimum 60 seconds). See [setup token locations](../DEPLOYMENT.md#one-time-setup-token).

The plaintext token is written to a protected local file and emitted at WARN for operator retrieval. Consumption/expiry removes the file on a best-effort basis; it does not remove previously retained logs. Restrict both surfaces.

### ABAC Context Rules

Scoped authorization uses the live `ServerModel.owner_id` and `ServerMembershipModel` grants, alongside capability denials and all-server assignment. Resource-specific guards resolve the server behind the target before applying those rules.

### WebSocket channel authorization

The handshake authenticates before accepting a socket. It takes an access JWT from `/ws?token=…`, or uses local zero-login for eligible tokenless requests. Use WSS for remote access, and omit query strings or redact `token` from `/ws` logs and traces, including at Nginx and the application server.

At subscription, authorization refreshes the live user, server memberships, and ownership (`owner_id`). `server:{id}` and `metrics:{id}` require server `view`; `server:{id}:console` requires `console.view`. Instance admins and Owners may use valid wildcard streams (`operation:*` requires admin authority, `admin:full`); server-level ownership alone is not enough. For non-admin/Owner callers, `operation:{id}` must resolve to an operation targeting a server on which the caller has `view`. See [WebSocket channels](../API.md#channels) for the complete rules.

The live admin/Owner predicate also recognizes a loaded legacy `global.servers.manage` grant, if present.

### WebSocket token lifetime

- The access JWT's `exp` sets the connection's authentication deadline. Standard access JWTs expire 15 minutes after issuance, not 15 minutes after connection. A JWT without `exp` uses a one-hour fallback from connection or token refresh.
- An eligible tokenless `local_zero_login` connection uses a 365-day session window.
- Clients can send `refresh_token` with a fresh access JWT for the same user to update the deadline; the message does not accept the opaque REST refresh token.
- Expired connections reject inbound non-refresh messages but existing console broadcasts do not independently enforce this deadline. The frontend disconnects on `auth_expired` and does not currently forward ordinary HTTP token rotation to its existing socket.

---

## Audit Log

### Cryptographic Hash Chain

The audit log uses a SHA-256 hash chain for tamper evidence.

```
row_hash = SHA-256(sorted-key JSON(audit_fields including previous_hash))
```

Each row includes the preceding hash. This provides tamper evidence on verification, not immutability: a caller with database write access can rewrite history and recompute the chain.

| Property | Detail |
|---|---|
| Algorithm | SHA-256 |
| Chain method | Previous hash included in current hash computation |
| Serialization | JSON (normalized via `_fmt_ts()` for consistent timestamps) |
| Verification | `verify_chain()` recomputes all hashes and reports mismatches |
| Detection | Verification can detect changes when the chain has not been recomputed |

### Timestamp Normalization

The `_fmt_ts()` function normalizes timestamps to ISO 8601 with Z suffix:
```
YYYY-MM-DDTHH:MM:SS.ffffffZ
```
This ensures identical hashes across write and verification reads regardless of SQLite's string-based datetime storage.

### Database Enforcement

- No database-level privilege restrictions exist: the default SQLite deployment has no per-user `UPDATE`/`DELETE` restrictions on audit tables, and no migration defines any
- Chain integrity verification: `verify_chain()` exists (it recomputes all hashes and reports mismatches), but **nothing schedules or calls it** — there is currently no automatic periodic integrity check running
- The scheduled cleanup job prunes old audit rows (30-day retention by default). Once pruning removes the beginning of the chain, default `verify_chain()` fails: it expects the first surviving row's `previous_hash` to be the all-zero genesis hash, but that row still references its deleted predecessor. HTTP request-summary logs are separate from the database chain.

### Query Format

There is no audit query endpoint. Server activity views are not a read API for the `audit_log` hash chain.

---

## Data Protection

### Encryption at Rest

| Data | Method |
|---|---|
| Encrypted backups | AES-256-GCM; not all backup tiers are necessarily encrypted |
| Passwords | Argon2id (memory-hard, GPU-resistant) |
| API keys | SHA-256 hash (unsalted) via `hash_api_key()`, never stored in plaintext |
| Master KEK (Class-C / secret vaults) | A 256-bit key wraps per-snapshot/secret data encryption keys |

### Persistent key files

Keys can be loaded from `config/` or configured paths. The JWT and backup key helpers attempt to repair overly broad POSIX modes; the master KEK rejects insecure modes, symlinks and nonregular files rather than applying that repair. Windows does not use POSIX mode checks; provision the required KEK explicitly and protect the file and parent directory with service-account ACLs. Private mode bits are not a substitute for protecting the containing directory or volume.

| File | Purpose | Creation |
|---|---|---|
| `jwt_private_key.pem` | RS256 signing key | Auto-generated and persisted on first boot if absent (`backend/app/modules/auth/infrastructure/jwt.py`) |
| `backup_encryption_key.bin` | 32-byte AES-256-GCM backup key | Auto-generated and persisted if absent (`backend/app/modules/storage/encryption.py`) |
| `master_kek.key` (or `ONX_MASTER_KEK_FILE`) | 256-bit master KEK for Class-C/secret vaults and KEK-encrypted Tier 2 archives | See [Master Key and Recovery](../DEPLOYMENT.md#master-key-and-recovery) for provisioning |

Keep access-controlled offline copies of the independent signing key, backup key and master KEK. Loss of an encryption key can make its artifacts unrecoverable; compromise of the signing key requires an authentication incident response.

### TLS

Shipped Compose serves HTTP through Nginx and publishes a separate HTTP backend port. Use HTTPS/WSS at a trusted edge and restrict backend reachability; the Nginx route masks do not cover direct backend traffic. Canonical HTTPS, private API ingress and a loopback-only diagnostics override are the D11 target under [ADR-0023](../decisions/0023-https-ingress-private-api-and-async-operations.md), not the shipped default.

### Secrets Management

- Secrets can come from environment variables or protected key files. The CurseForge key can also be set in the UI and stored encrypted in the panel secret vault. `config/settings.yaml` persists live settings; there is no HashiCorp Vault integration.
- Keep real secret values out of source and documentation. Persist key files and back them up offline.

### Functional outbound traffic

Catalog search, add-on and pack inspection/download contact Modrinth or CurseForge when invoked; pack-side classification can send JAR digests to Modrinth. Provisioning resolves Minecraft and loader versions and downloads runtime assets from upstream distributors. Configured exposure uses playit or Cloudflare, and GitHub integration makes Git/API requests for connected repositories. These flows may disclose search terms, versions or hashes, target/claim metadata or repository details as appropriate to the action. Local metrics and the presence of OpenTelemetry APIs do not establish a remote telemetry destination or prove a universal absence of egress.

---

## Rate Limiting

### Architecture

Rate limiting is a single `RateLimitMiddleware` keyed per `client_ip:path`:

| Layer | Scope | Mechanism |
|---|---|---|
| Application (REST) | Per `client_ip:path` pair | In-memory sliding window — **default 60 requests per minute** (globally configurable via settings `rate_limit_per_minute`), no per-route or per-user tiers |
| WebSocket | Per-connection message rate | 50 messages/second (`WSRateLimiter`) |

There are no `X-RateLimit-*` headers. On exceeding the limit the middleware returns `429 Too Many Requests` with a `Retry-After` header.

---

## Session Management

### Session Tokens

- No durable device/session-family record or user-facing remembered-device controls
- Refresh tokens are stored as SHA-256 hashes in the database
- Rotated on each refresh — old token is revoked, new token is issued
- Not bound to a user agent or IP: the `refresh_tokens` table stores `token_hash`, `expires_at`, `user_id`, `is_revoked`, and `revoked_at` (IP/user-agent fields exist only on `audit_log`, for a different purpose)

### Revocation

| Mechanism | Scope | Method |
|---|---|---|
| User logout | Supplied refresh credential | Revokes the matching unrevoked hash owned by the caller; existing JWTs can survive until expiry |
| Account deactivation | Account, API keys and connected sockets | Blocks normal JWT/refresh use while inactive, revokes API keys and disconnects sockets; outstanding refresh rows are not revoked |
| Token rotation | Single refresh | Revokes the old token and issues a replacement |

There is no shipped administrator force-logout endpoint. Reactivating an account can make an otherwise valid refresh row usable again. Asynchronous rotation can race logout because logout targets the presented row, not its successor.

### Inactive Session Cleanup

- Expired and revoked refresh tokens (`expires_at < now` or `is_revoked = 1`) are pruned automatically by `run_cleanup_task` (`backend/app/tasks/definitions/cleanup_task.py`), which is registered and scheduled idempotently on startup via `ensure_cleanup_cron_job()` (`backend/app/main.py`) as the daily cron job `system_cleanup_daily` (`interval:86400s`, `cleanup_refresh_tokens: True`)

### Accepted v0.1.1 targets — pending implementation

- **D11/D12:** Canonical HTTPS and private API ingress ([ADR-0023](../decisions/0023-https-ingress-private-api-and-async-operations.md)); enforce exact loopback Host/Origin and browser intent independently of native credentials, and close stale local sockets when the boundary changes ([ADR-0013](../decisions/0013-local-zero-login-and-exposure-gate.md)).
- **D13/D15/D16 (Wave 1):** Secure HttpOnly cookie sessions, opt-in Remember Me, idle and absolute limits, CSRF proof, coordinated rotation and revocation; one-use, 30-second WebSocket tickets with exact Origin and outbound authorization; bootstrap completes on Login without issuing a browser session. Administrative revocation is planned as part of account deactivation, not currently available as a force-logout action. See [ADR-0022](../decisions/0022-cookie-sessions-csrf-and-ws-tickets.md).
- **D14 (Waves 0/1):** Isolated Electron launcher and panel profiles, coordinated connection intent and no certificate bypass ([ADR-0018](../decisions/0018-electron-desktop-shell-and-supervision.md)).
- **D17 (post-v0.1.1):** [Passkeys and break-glass account recovery](../roadmap/v0.1.1.md#planned-for-future-releases-post-v011) need a stable RP origin, operator recovery, domain migration and tested authenticators/clients.
- **D18 (Wave 1):** Check the presented credential's scope when issuing invites and on other restricted actions; restrict VPS docs and metrics, redact secrets, anchor the audit chain before pruning, and use only `onx_` API keys. See [ADR-0012](../decisions/0012-rbac-v2-and-http-ws-authorization.md).

---

## Container Deployment Security & Docker Socket Privilege Boundary

### Default Deployment (Fully Isolated)

In standard Docker Compose deployments (`docker-compose.yml`), ONX Manager containers run
in an unprivileged, isolated sandbox:
- The backend container runs as a non-root user (`app`, UID 1001, GID 1001).
- No host sockets are mounted.
- Named volumes persist the database, server data, and configuration (`onx-db-data`, `onx-server-data`, `onx-config`).
- Containers cannot interact with the host Docker daemon or create sibling containers.

### Container hardening defaults

Every container spawn path (server runtime, installer, isolated test, and bot
runner) uses `backend/app/core/container_hardening.py`, which enforces:

- `--cap-drop=ALL`
- `--security-opt=no-new-privileges:true`
- `--pids-limit=2048`
- `--user <uid>:<gid>` with a non-root fallback of `1000:1000`
- exactly one bind mount, targeting `/data`, when server data is mounted
- recursive `/data` ownership preparation before a non-root start; any failure
  fails closed with `ContainerHardeningError`

### Electron desktop IPC origin lock

The shipped desktop shell (`desktop/src/main.js`) uses one sandboxed, context-isolated window without Node integration for launcher and panel, with a shared browser session. Saved profiles are URL/label metadata, not isolated credential stores. Remote HTTP is accepted today; HTTPS uses ordinary certificate validation. The current navigation and IPC checks are:

- `will-navigate` permits only the launcher file URL or the active panel target
  origin; other `http(s)` URLs open in the system browser.
- Privileged IPC handlers call `assertLauncherSender()` to compare the exact launcher file URL, using the sender frame URL with a webContents URL fallback. This is not an independent main-frame identity check.
- `setWindowOpenHandler` denies in-app popups and forwards external `http(s)`
  links to the OS browser.
- A `did-fail-load` for the active origin returns to the launcher screen instead
  of leaving a blank failed page.

### Docker-outside-of-Docker (DooD) Opt-In Override (`docker-compose.dood.yml`)

An opt-in override profile (`docker-compose.dood.yml`) is provided for environments where ONX Manager runs inside
Docker and must control Minecraft containers on the host Docker daemon.

DooD resolves RCON using the inspected container IP and internal port (normally `25575`). Native Docker, or DooD when no container IP is available, uses `127.0.0.1` and the published host port. `ONX_DOCKER_NETWORK` defaults to `bridge`; the DooD override defaults to `onx-dood`, shared by the backend and sibling containers.

> [!CAUTION]
> **Host Privilege Escalation Attack Surface:**
> Mounting `/var/run/docker.sock` exposes the host Docker daemon API to the container.
> Possession of the Docker daemon socket is equivalent to host `root` access:
> 1. An attacker who gains code execution in the container can execute arbitrary host `docker`
>    commands (e.g. `docker run -v /:/host_root alpine chroot /host_root`).
> 2. They can create privileged containers, access host devices, or modify host filesystems.
>
> **Enforced Guardrails:**
> - The socket mount is **strictly opt-in** via `docker-compose.dood.yml` and is **never**
>   present in `docker-compose.yml`.
> - Automated CI tests (`test_default_compose_never_mounts_docker_socket`) enforce that
>   `docker-compose.yml` never contains `docker.sock`.
> - Sibling volume paths require explicit host bind configuration via `ONX_HOST_DATA_DIR`
>   to prevent volume path leakage across container boundaries.

---

See the [API reference](../API.md) and [system architecture](ARCHITECTURE.md).

