# Security Architecture

Authentication, authorization, audit, data protection, rate limiting, and session management. See the [permission contract](../../contracts/permissions.yaml) for route mappings and role definitions.

This guide covers the `0.1.1` checkout. Later proposals are marked separately.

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

The host-only browser access cookie expires after 15 minutes. The host-only refresh cookie is restricted to `/api/v1/auth`. Both are `Secure; HttpOnly; SameSite=Lax`; neither appears in JSON or JavaScript storage.

The server stores refresh credential digests and consumes each refresh once in a database transaction. Reuse revokes the session family. Tabs serialize rotation with a same-origin browser lock and share only nonsecret change signals.

### API Keys

- Generation and authentication use only the `onx_` prefix. Reissue legacy keys rather than converting them to browser sessions.
- Credential-scoped enforcement: effective permissions are the intersection of the presented key's explicit scopes and the live user's current role/denials (`_intersect_api_key_permissions` in `backend/app/core/auth_utils.py`, enforced per-server by `_api_key_satisfies_server_actions` in `backend/app/api/deps.py`). An API key can never escalate beyond its own scopes, bypass server membership, or outlive user deactivation.
- Storage: SHA-256 hash via `hash_api_key()` (`backend/app/core/security.py`) — **unsalted** (not currently salted or peppered)
- Display: Shown once at creation, never retrievable afterward

### Documentation & metrics exposure

The four documentation paths are public contract entries. Runtime visibility is a separate check:

- `/docs`, `/docs/oauth2-redirect`, `/redoc`, `/openapi.json`, and `/metrics` are not public on VPS, including in debug mode.
- On Local, docs require direct loopback and metrics require direct loopback or an authenticated Owner/admin. The bundled Compose frontend blocks these endpoints.

### Login Flow

`POST /api/v1/auth/login` validates the identifier and password and sets the cookies if the exact browser Origin and intent proof match. Sign-in returns nonsecret session metadata. `POST /api/v1/auth/refresh` rotates cookies, without extending the session idle deadline. A successful remote bootstrap goes to sign-in; it does not set session cookies.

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

The [route contract](../../contracts/permissions.yaml) tracks 226 live routes (225 HTTP method/path pairs and one WebSocket). `missing` means no recognized declarative dependency, not public access. Self-service session and ticket routes require browser authority; other `missing` routes can apply in-handler role, account and server-scope checks.

### Server-scoped files & the sensitive-file guard

Mutating Files API routes (`PUT /content`, `DELETE`, `POST /upload`, `POST /mkdir`,
`PUT /live-state/content`) gate on `require_server_permission("server.{id}.files")`.
Read routes (`GET` list, `GET /content`, `GET /download`, `GET /live-state`,
`GET /live-state/content`) gate on `require_files_read_permission()`, which
requires `server.{id}.files.read` by default and accepts `server.{id}.files.logs`
when `?scope=logs` is requested (so `viewer` server members can inspect logs
without reading arbitrary server files). Application secret files (`.env` and
`.env.*`) and protected metadata directories (`.git`, `.onx`, `.onx-manager`) are blocked via `SENSITIVE_FILENAMES` / `_assert_not_sensitive` in
`backend/app/api/v1/routers/files.py` (case-insensitive match returning `403`).
Standard server configuration files (`server.properties`, `eula.txt`) are
editable by authorized server managers; reads and downloads of `server.properties` automatically redact `rcon.password` (and writes preserve the stored password when the redacted placeholder is unchanged). Error responses and structured logs similarly redact credentials and tokens.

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

Passwordless Local Owner access requires a loopback-only Local Panel, a valid loopback Host on the active port, a direct loopback peer and no proxy headers. Browser requests need same-origin intent (`X-ONX-Intent: 1` and exact `Origin` on mutations); native callers can prove a host-private capability. **Panel Exposure** and non-loopback binds require an Owner password; authorized **Server Exposure** is independent and warns when `online-mode=false` or `white-list` is disabled (reading real branch `server.properties` without forced-whitelist overrides). Turning exposure **Off** disables the managed provider route, not Docker's host port bind. Playit retains `main`'s hostname allocation across unexpected crashes; managed **Cloudflare TCP** uses connector-only credentials (never storing high-privilege Cloudflare API tokens) and fails closed with `INGRESS_CHANGED` if a branch game port changes. See [Local capability](../DEPLOYMENT.md#local-capability) and [Panel and Game Exposure](../DEPLOYMENT.md#panel-and-game-exposure).

### One-time setup token

Fresh installations require a one-time token for `/api/v1/setup/bootstrap` unless the panel is in the `local` profile and bound only to loopback. It expires after 30 minutes by default (configurable, minimum 60 seconds). See [setup token locations](../DEPLOYMENT.md#one-time-setup-token).

The plaintext token is written to a protected local file and emitted at WARN for operator retrieval. Consumption/expiry removes the file on a best-effort basis; it does not remove previously retained logs. Restrict both surfaces.

### ABAC Context Rules

Scoped authorization uses the live `ServerModel.owner_id` and `ServerMembershipModel` grants, alongside capability denials and all-server assignment. Resource-specific guards resolve the server behind the target before applying those rules.

### WebSocket channel authorization

The backend consumes a single-use, 30-second opaque ticket presented in the WebSocket subprotocol list alongside `onx.v1`. Admission uses exact Origin and live session or Local authority. No cookie JWT or ticket is accepted in the URL. Remote panels use WSS.

At subscription, authorization refreshes the live user, server memberships, and ownership (`owner_id`). `server:{id}` and `metrics:{id}` require server `view`; `server:{id}:console` requires `console.view`. Instance admins and Owners may use valid wildcard streams (`operation:*` requires admin authority, `admin:full`); server-level ownership alone is not enough. For non-admin/Owner callers, `operation:{id}` must resolve to an operation targeting a server on which the caller has `view`. See [WebSocket channels](../API.md#channels) for the complete rules.

The live admin/Owner predicate also recognizes a loaded legacy `global.servers.manage` grant, if present.

### WebSocket token lifetime

- Browser socket deadline is the earliest of the access-cookie, idle, and absolute deadlines. No traffic is required to close an expired connection.
- Subscription and outbound authority are checked. Slow recipients are bounded and can be disconnected without delaying healthy delivery.
- Logout, deactivation, and relevant Local or privilege changes invalidate affected connections and tickets. A reconnect starts with a new ticket; REST, not socket history, is authoritative for operation state. Run one backend worker.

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
- Audit pruning verifies chain integrity before recording the retained boundary. Verification checks against the stored retention anchor after pruning. It does not protect against an attacker who can rewrite the entire database.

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

Base and Docker-outside-of-Docker (DooD) Compose keep the raw API on the service network. Terminate remote HTTPS/WSS at the trusted edge and forward the canonical origin. The optional [diagnostic override](../../docker-compose.dev-api.yml) publishes only `127.0.0.1:8000`; it is not remote ingress. See [ADR-0023](../decisions/0023-https-ingress-private-api-and-async-operations.md).

### Secrets Management

- Secrets can come from environment variables or protected key files. The CurseForge key can also be set in the UI and stored encrypted in the panel secret vault. `config/settings.yaml` persists live settings; there is no HashiCorp Vault integration.
- Keep real secret values out of source and documentation. Persist key files and back them up offline.

### SSRF Download Allowlist & Redirect Protection

All verified artifact downloads (`backend/app/modules/versioning/infrastructure/download_allowlist.py`) enforce an explicit host allowlist (**16 direct** HTTPS hosts plus `github.com` release downloads and **3** GitHub redirect asset hosts = **20 effective** hosts; server-specific extras are opt-in via `p55-settings`). Every initial URL and every manually followed redirect hop (`MAX_REDIRECT_HOPS = 5`) enforces HTTPS on port 443, rejects userinfo and literal IPv4/IPv6 addresses, applies IDNA normalization, and resolves DNS while rejecting private, loopback, link-local, multicast, or mixed public/private answers.

### Functional outbound traffic

Catalog search, add-on and pack inspection/download contact Modrinth or CurseForge when invoked; pack-side classification can send JAR digests to Modrinth. Provisioning resolves Minecraft and loader versions and downloads runtime assets from upstream distributors. Configured exposure uses playit or Cloudflare, and GitHub integration makes Git/API requests for connected repositories. These flows may disclose search terms, versions or hashes, target/claim metadata or repository details as appropriate to the action. Local metrics and the presence of OpenTelemetry APIs do not establish a remote telemetry destination or prove a universal absence of egress.

### Operational Security Caveats

- **Non-loopback HTTP:** Browser sign-in requires HTTPS (`Secure` cookies); plaintext remote HTTP is unsupported.
- **External databases:** External plugin SQL databases (MySQL/PostgreSQL/MariaDB managed outside `/data`) are outside ONX Manager's backup and rollback scope.
- **Single-worker process boundary:** WebSocket ticket replay prevention, active socket revocation, and rate limits are process-local (`--workers 1`).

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

### Browser session limits

| Browser choice | Idle limit | Absolute limit |
|---|---|---|
| Default (session-only cookies) | 12 hours | 24 hours |
| Remember Me | 14 days | 30 days |

Background reads, socket pings, ticket minting, focus and renewal do not extend idle time. Authorized meaningful mutations can extend idle time but not the absolute deadline.

Logout and session revocation invalidate the durable session including current access-cookie authority. Password changes and deactivation revoke affected sessions; later reactivation does not restore them. Users can inspect and revoke their own sessions from **Settings → Sessions & Devices**.

### Desktop isolation and deferred authentication work

- Electron separates launcher authority from per-profile panel sessions and does not bypass certificate checks ([ADR-0018](../decisions/0018-electron-desktop-shell-and-supervision.md)).
- **Planned after v0.1.1:** [Passkeys and break-glass account recovery](../roadmap/v0.1.1.md#planned-for-future-releases-post-v011) need a stable RP origin, operator recovery, domain migration and tested authenticators/clients.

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

### File access and path races

The [path allowlist](../../backend/app/core/allowlist.py) checks server-relative paths. On supporting POSIX systems, descriptor-relative traversal opens each directory with `O_NOFOLLOW` and checks the final open rather than relying on an earlier pathname check. This limits symlink substitution between validation and use (TOCTOU). Windows checks reject reparse points, including junctions; do not assume POSIX descriptor semantics there. A game container gets server data, not the panel’s Docker socket.

### Electron desktop IPC origin lock

Electron **45.6.1** uses separate sandboxed, context-isolated windows without Node integration. Launcher IPC checks the launcher window and main frame; panel preload does not expose the launcher bridge. Each panel profile has persistent isolated storage. Remote connections use HTTPS with normal trust validation. A failed candidate does not commit a profile.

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

