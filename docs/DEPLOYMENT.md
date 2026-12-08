# Deployment Guide

1. **[Native installer](#option-1-native-installer)** (recommended): manage Minecraft containers directly through host Docker, without forwarding the socket into a panel container.
2. **[Docker Compose with DooD](#option-2-docker-compose-with-dood)**: run the panel in containers with opt-in access to host Docker.
3. **[Desktop App](#option-3-desktop-app)**: launch an installed Local Panel or connect to a Remote VPS.

Linux with Docker Engine and Windows with Docker Desktop (WSL 2, Linux containers, Simple Mode) are the native deployment paths. Advanced Mode is not supported on native Windows; a Windows client can manage a supported remote Linux panel. DooD is opt-in, with Linux host Docker as the reference; Docker Desktop bind/network behavior, rootless Docker and SELinux configurations are not established equivalents. macOS has source/install paths and limited CI smoke coverage, not verified deployment parity or a signed desktop release. The base Compose stack without DooD is panel-only, and SQLite is the supported deployment database.

## Access and First-Run Matrix

These are fresh-install defaults for explicitly selected profiles. `ONX_DEPLOYMENT_PROFILE` is a panel setting, separate from each server's Simple/Advanced Mode. The configured and active bind must both be loopback-only for local auto-authentication, and requests must come directly from loopback.

| Profile | Bind address | Default access mode | Auth mode | One-Time Setup Token | Panel / API URL (default ports) |
|---|---|---|---|---|---|
| `local` | Loopback (`127.0.0.1` or `::1`) | `LOCAL` | `local_zero_login` only while uninitialized or in `LOCAL`, and only without a configured password; otherwise JWT | No | Same origin, e.g. `http://127.0.0.1:8000/` and `/api/v1/…` |
| `local` | Non-loopback | `GLOBAL` | JWT | Required for first setup | Native panel/API on port `8000`; use HTTPS or an SSH tunnel |
| `vps` | Loopback | `GLOBAL` | JWT | Required for first setup | Same origin, e.g. `http://127.0.0.1:8000/` and `/api/v1/…`; use a tunnel for remote administration |
| `vps` | Non-loopback | `GLOBAL` | JWT | Required for first setup | Use the [protected panel origin](#remote-panel-ingress). Native serves the built panel/API; Compose serves the panel and proxied API on `80` and also publishes a raw API port on `8000`. |

`LOCAL` permits self-registration as a Viewer; `GLOBAL` is invite-only. Updating access mode does not change the deployment profile. In `local_zero_login`, the panel opens without `/setup` or `/login`. Set Owner credentials before enabling external exposure or changing the bind to a non-loopback address. Attempting `LOCAL` → `GLOBAL` without a password returns `403 PASSWORD_REQUIRED_FOR_EXPOSURE` and leaves the mode unchanged, so it does not lock out the Owner.

If you start Uvicorn manually on loopback without setting a profile, the application settings default to `vps` (JWT and a setup token), but the initial access mode defaults to `LOCAL`. Set the profile explicitly to get the installer defaults above.

### One-Time Setup Token

The token is single-use and expires after 30 minutes by default. Get it from `onx logs`, `journalctl -u onx-manager -n 40` on Linux with systemd, or `backend/config/.bootstrap_token` on the native host. In Compose use `docker compose -f docker-compose.yml -f docker-compose.dood.yml logs backend` (base-only: `docker compose logs backend`). Set `ONX_BOOTSTRAP_TOKEN` before first boot to supply your own. For a backend-generated token, restart the backend if it expires before setup.

If the setup screen or API response suggests `docker compose logs onx-backend`, use `backend` instead: `onx-backend` is the container name, not the Compose service. `docker logs onx-backend` addresses the container directly. Treat the setup token and logs containing it as credentials.

## Option 1: Native Installer

From a release checkout on Linux (`install.sh` also has a macOS path; see platform scope above):

```bash
git clone --branch v0.1.0 --depth 1 https://github.com/mohamed-hisham-swidan/onx-manager.git
cd onx-manager
./install.sh --mode=vps --yes
```

With no flags, `./install.sh` prompts for a deployment profile (default: `vps`). With `--yes` or no usable terminal, it selects `vps` unless you supply `--mode`. When creating a new `.env`, `--mode=vps` writes `0.0.0.0` and `--mode=local` writes `127.0.0.1`; the installer leaves an existing bind setting unchanged.

On Windows, extract the [`v0.1.0` ZIP](https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/tags/v0.1.0.zip) and run `powershell -ExecutionPolicy Bypass -File .\install.ps1` from `onx-manager-0.1.0`; see [Windows Docker Desktop setup](getting-started.md#windows-docker-desktop). Fetching the [tagged `install.sh`](https://raw.githubusercontent.com/mohamed-hisham-swidan/onx-manager/v0.1.0/install.sh) alone does not pin an install: the script fetches `master` by default when there is no local source checkout.

The native installers provision Python 3.12 via `uv`, build the SPA for FastAPI to serve, and run `alembic upgrade head`. `install.sh --mode=vps` can install `onx-manager.service` on Linux with systemd. It sets `WorkingDirectory=${INSTALL_DIR}/backend` and, when creating `.env`, writes the absolute SQLite URL `ONX_DATABASE_URL=sqlite+aiosqlite:///${BACKEND_DIR}/data/onx.db`.

The current checkout's native installers accept system Node major 20 or newer with npm, or provision portable Node 22. The `v0.1.0` tag accepted major 18 or newer; neither check guarantees compatibility with the locked dependencies. Use Node 22.13+ within 22.x, or see the [exact frontend test floor](DEVELOPMENT.md#prerequisites). Interactive installs on the current checkout update progress on one line. To stream full output, pass `--verbose` to `install.sh` or `-VerboseOutput` to `install.ps1`.

On Linux/macOS: `onx start`, `onx stop`, `onx restart`, `onx status`, `onx logs`, `onx open`, `onx update`, and `onx version`. The Windows shim supports `start`, `stop`, `restart`, `status`, `logs`, and `open`.

> [!WARNING]
> Run the backend with **`--workers 1` only**. RCON clients, rate limits, `InProcessQueue`, and APScheduler are process-local. The systemd unit and Docker startup already use one worker.

**Before submitting an Owner password remotely**, configure [protected panel ingress](#remote-panel-ingress). A fresh native `vps` install is not a TLS endpoint.

## Option 2: Docker Compose with DooD

Use Docker with Compose v2.24+ (the base file uses long `env_file` syntax). The panel builds from source; no prebuilt panel image is published for `v0.1.0`. The base `docker-compose.yml` alone runs the UI/API without host Docker access and cannot start Minecraft servers.

Start from the tagged clone above or the [`v0.1.0` ZIP](https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/tags/v0.1.0.zip) extracted to `onx-manager-0.1.0`. Copy `.env.example` to `.env` if it does not already exist. Add `ONX_HOST_DATA_DIR` to `.env` with the **absolute host path** to the servers directory, e.g. `ONX_HOST_DATA_DIR=/opt/onx-manager/backend/data/servers`. In PowerShell with Docker Desktop, use forward slashes, e.g. `C:/onx-manager/backend/data/servers`. See the [copy/paste setup](getting-started.md#option-2-docker-compose-with-dood). Keeping the value in `.env` makes the override work from new terminals.

> [!CAUTION]
> DooD mounts `/var/run/docker.sock`: the backend container has root-equivalent access to the host. Keep the panel off untrusted networks unless protected by TLS, authentication, and network controls. Keep **`--workers 1`** if customizing startup.

> [!WARNING]
> The current Compose stack publishes `${ONX_API_PORT:-8000}:8000` on all host interfaces by default, bypassing Nginx. This is the backend API, **not the SPA or login UI** (`ONX_STATIC_DIR=off`). Remove the backend host mapping in your deployment copy, or bind it to `127.0.0.1` only for deliberate local diagnostics. Do not expose it directly to the Internet. Protect the frontend's HTTP listener separately.

```bash
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.dood.yml ps
curl -fsS http://127.0.0.1:${ONX_PANEL_PORT:-80}/health
docker compose -f docker-compose.yml -f docker-compose.dood.yml logs backend
```

The override mounts the host servers directory at `/app/data/servers` and `${ONX_HOST_DATA_DIR}/../host-state` at `/app/data/host-state` (override the latter with `ONX_HOST_STATE_HOST_DIR`).

## Local capability

The passwordless Local panel keeps direct same-origin browser access by default.
To require a host-private launcher or CLI capability, run these commands from the
installed backend directory using its Python environment and the same OS account
that runs the backend:

```sh
python -m app.core.local_capability issue
python -m app.core.local_capability verify
python -m app.core.local_capability enable
```

Use `verify --port PORT` and `enable --port PORT` if the running Local panel chose a
different port. You can also enable the requirement from **Settings → Sessions &
Devices** when connected through a launcher that presents the capability. A
plain browser cannot enable the switch or retain passwordless access after it is on.

The credential lives at `config/local-authority/capability`, never in a URL,
terminal output, environment variable, or browser storage. POSIX requires a
service-account-owned `0700` directory and `0600` regular file. Windows requires
NTFS with a protected ACL for the running account (and optionally SYSTEM); do
not move the file to a shared directory, junction, or network drive.

To rotate or recover a lost credential, stop the Local backend, run `rotate`
in place of `issue` as the backend account, then restart and run `verify`.
Rotation preserves the persisted requirement. To restore ordinary direct
browser access, run `disable` after verification. Do not remove the protection
or print the credential to work around a permission error.

Keep the backend on one worker: WebSocket tickets and active socket revocation
are process-local. Do not enable a multi-worker deployment.

## Remote Panel Ingress

Use one canonical HTTPS origin at the domain root, e.g. `https://panel.example.com/`. The SPA, `/api/v1`, `/health`, and `/ws` must be on the same origin; mounting under a subpath is not supported. Set this up before submitting `/setup` credentials. The preferred reference topology is Nginx:

Set `ONX_PANEL_ORIGIN=https://panel.example.com` on the backend to pin that origin for browser sessions and invite links. Use an origin only: no trailing slash, path, query, or fragment. Include the port if it is not the default HTTPS port.

- **Native Linux:** Bind the backend to `127.0.0.1` with the `vps` profile; serve the built SPA from that backend. Terminate TLS at host Nginx and proxy `/` (including API and WebSocket paths) to the backend's loopback port.
- **Compose:** Proxy to the frontend Nginx, not directly to `backend:8000`. For host Nginx, bind the frontend publish to loopback; for an Nginx edge in Compose, join the frontend's network and publish only the edge. Keep `backend` reachable by service DNS without a host port. The shipped Compose files do **not** implement that private-by-default layout yet; adjust binds/publishes and firewall rules before opening the edge. The planned default removes the backend publish from base and DooD, with a separate opt-in `127.0.0.1:8000` diagnostic override and corrected forwarded-scheme handling.

Forward the canonical `Host` and trusted scheme/client metadata, replacing untrusted client forwarding headers at the edge and trusting only the intended proxy hops. The bundled frontend Nginx currently uses its immediate HTTP scheme for `X-Forwarded-Proto` behind a TLS edge; do not assume the backend sees the original scheme. Forward `Upgrade`/`Connection` for `/ws` over upstream HTTP/1.1 and set idle timeouts for long-lived connections. Log paths without WebSocket query credentials. Check upload limits and timeouts at **every** hop (the bundled proxy's body limit is `1024m`); a successful login does not validate WebSockets or large uploads. Verify first-run/login, authenticated API, WebSocket reconnect, and representative uploads through the canonical origin before relying on an ingress.

For a host Nginx edge, put the following in the `http` context. The upstream shown is native; for host Nginx in front of Compose, use the **loopback-published frontend** port instead. Install a certificate for the canonical hostname before enabling the listener.

```nginx
map $http_upgrade $onx_connection {
    default upgrade;
    ''      close;
}
log_format onx_path '$remote_addr "$request_method $uri" $status';

server {
    listen 443 ssl;
    server_name panel.example.com;
    ssl_certificate     /etc/nginx/tls/panel.fullchain.pem;
    ssl_certificate_key /etc/nginx/tls/panel.key;
    access_log /var/log/nginx/onx-access.log onx_path;
    client_max_body_size 1024m;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host panel.example.com;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $onx_connection;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Forwarded "";
        proxy_set_header CF-Connecting-IP "";
        proxy_read_timeout 3600s;
    }
}
```

Keep access logging at downstream hops credential-safe as well. A path-only edge log does not prevent the bundled frontend or backend from logging the query string.

Use a publicly trusted certificate or a private CA trusted by every client, including both Electron's connection probe and its browser renderer. Do not bypass certificate verification. VPS browser sign-in requires HTTPS, even if the panel is reachable only over SSH. To keep the panel private, bind the **TLS edge** to loopback, forward that listener over SSH, and open the configured HTTPS hostname and port locally. The certificate must still match that hostname. Do not tunnel directly to the plaintext backend or the raw Compose API for browser sign-in.

### Outbound Network Access

Private ingress is not an offline deployment. Installation/builds fetch dependencies and images; provisioning and Marketplace actions can fetch Minecraft and loader metadata/artifacts, Modrinth metadata and files, and CurseForge content when configured. Configured integrations may contact GitHub, Playit.gg, Cloudflare, or S3-compatible storage. Keep egress available to the providers you use; closing the API host port is independent of egress or DooD game networking.

## Option 3: Desktop App

The [desktop app](../desktop/README.md) connects to a **Remote VPS** without a local installation, or opens a native install as the **Local Panel**. The Desktop App does not replace the native installer. On Windows, **ONX Manager (Web)** opens the panel in a browser.

## Upgrading

Stop the native backend and back up `backend/data` and `backend/config` first.

- **Branch checkout:** `onx update` runs `git pull --ff-only` against the current branch's upstream, then re-runs the local installer.
- **Detached release tag** (such as `v0.1.0`): fetch the new release tag, check it out, then re-run `./install.sh`. `onx update` does not switch tags.

The native installers and Docker image run `alembic upgrade head` directly. `launcher.py` and Electron run the schema reconciler before launching the backend. See [Database Migrations & Compatibility Floor](#database-migrations--compatibility-floor).

`onx update` is a branch helper, not a transactional release updater. It does not prove backup recovery, validate the new instance, or revert failed migrations. The `v0.1.1` release is planned as a clean installation baseline, with no supported in-place `v0.1.0` migration promise. A safe release upgrade workflow from `v0.1.1` onward is planned, not shipped; see [upgrade compatibility](VERSIONING.md#upgrade-compatibility).

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `ONX_DEPLOYMENT_PROFILE` | `vps` | Panel UI profile (`vps` or `local`) |
| `ONX_PANEL_PORT` / `ONX_API_PORT` | `80` / `8000` | Host port mappings used by `docker-compose.yml` |
| `ONX_PANEL_BIND_HOST` / `ONX_PANEL_BIND_PORT` | `127.0.0.1` / `8000` | Uvicorn bind address and port. A new installer `.env` uses `0.0.0.0` for `vps` and `127.0.0.1` for `local`; `docker-compose.yml` sets `0.0.0.0` inside the container. |
| `ONX_STATIC_DIR` | Auto-detects `frontend/dist` when available | Path to built SPA; `off` disables backend static serving |
| `ONX_DATABASE_URL` | `sqlite+aiosqlite:///data/onx.db` (`sqlite+aiosqlite:////app/data/onx.db` in Compose) | SQLite deployment URL. PostgreSQL URLs are recognized, but the release migration chain is SQLite-specific; see [Database Architecture](architecture/DATABASE.md). |
| `ONX_JWT_PRIVATE_KEY` / `ONX_JWT_PRIVATE_KEY_PATH` | Auto-generated file if not configured | RSA signing key; generated files use mode `0600` on POSIX |
| `ONX_BACKUP_ENCRYPTION_KEY_PATH` | `config/backup_encryption_key.bin` by default | 32-byte AES key, generated if missing (`0600` on POSIX) |
| `ONX_MASTER_KEK` / `ONX_MASTER_KEK_FILE` | See [Master Key and Recovery](#master-key-and-recovery) | KEK for encrypted vault data and Tier 2 archives |
| `ONX_STORAGE_BACKEND` | `local` | Set to `s3` for [S3 backup storage](#s3-backup-storage). |
| `ONX_S3_BUCKET` | *(unset)* | Required when `ONX_STORAGE_BACKEND=s3`. |
| `ONX_S3_REGION` | `us-east-1` | S3 bucket region. |
| `ONX_S3_ACCESS_KEY_ID` / `ONX_S3_SECRET_ACCESS_KEY` | *(unset)* | Optional explicit S3 credentials. |
| `ONX_S3_ENDPOINT_URL` / `ONX_S3_PREFIX` | *(unset)* | Optional endpoint URL and object-key prefix. |
| `ONX_HOST_DATA_DIR` | *(required for DooD; no default)* | Absolute host path for sibling Minecraft container volume mounts in `docker-compose.dood.yml` |
| `ONX_HOST_STATE_HOST_DIR` | `${ONX_HOST_DATA_DIR}/../host-state` *(in DooD)* | Optional override for the host path bind-mounted to `/app/data/host-state` |
| `ONX_DOCKER_NETWORK` | `bridge` in code; `onx-dood` in the DooD override | Docker network for managed containers; override via environment |
| `ONX_BOOTSTRAP_TOKEN` / `ONX_BOOTSTRAP_TOKEN_TTL_SECONDS` | *(auto-generated)* / `1800` | Optional pre-set One-Time Setup Token (e.g. in `.env` for automated VPS/Docker bootstrap) and token TTL in seconds (default 30 minutes) |
| `ONX_CURSEFORGE_API_KEY` | *(unset)* | Optional CurseForge API key (can also be set in Settings UI) |
| `ONX_HOST_RAM_RESERVE_MB` / `ONX_HOST_CPU_RESERVE` | Profile-derived | Positive values override the [resource reserves](#resource-reserves) |
| `ONX_DEBUG` / `ONX_LOG_LEVEL` | `false` / `INFO` | Debug flag and logging verbosity |

### S3 Backup Storage

Set `ONX_STORAGE_BACKEND=s3` and `ONX_S3_BUCKET`, plus any optional S3 settings listed above. Configure these through the environment; there is no UI setting. Tier 1 snapshots remain on local disk; Tier 2 archives stored in S3 require encryption.

### Master Key and Recovery

On POSIX (Linux/macOS), backend startup creates the configured KEK file if missing (default `config/master_kek.key`, mode `0600`). An inline `ONX_MASTER_KEK` skips creation only when no file is configured; if both are set, the file wins. `install.sh` also creates `backend/config/master_kek.key` if absent. Docker Compose pins `/app/config/master_kek.key` on `onx-config`; the DooD override inherits it.

On native Windows, neither startup nor `install.ps1` provisions a KEK. The default backup tier, `tier_1`, does not require it. Without `ONX_MASTER_KEK` or `ONX_MASTER_KEK_FILE`, an encrypted `tier_2` backup request (the default for that tier) returns `201` when queued but then fails in the background backup worker. Vault requests that require an unconfigured KEK return `503 MASTER_KEK_MISSING`. The Tier 2 worker can generate a KEK at an explicitly configured file path.

Back up both encryption keys: losing the master KEK makes vault snapshots, vault secrets, and KEK-encrypted archives unrecoverable; losing `backup_encryption_key.bin` makes backups encrypted with that key unrecoverable.

### Resource Reserves

Let `R` be total host RAM in MiB and `C` total logical CPU cores (honoring Linux cgroup limits). A positive override takes precedence and is capped at the detected total; a positive live settings override takes precedence over the environment. Without a CPU override, the reserve is `0.0` when `C <= 1`.

| Profile | RAM reserve (MiB) | CPU reserve (cores) |
|---|---|---|
| `local` | `min(max(4096, int(0.25 × R)), max(512, int(0.60 × R)))` | `round(min(max(1.0, round(0.25 × C, 2)), C - 1.0), 2)` |
| `vps` | `min(max(1024, int(0.15 × R)), max(512, int(0.50 × R)))` | `round(min(max(0.5, round(0.10 × C, 2)), C - 1.0), 2)` |

For `R < 512 MiB`, both default RAM formulas return `512 MiB`; only a positive explicit RAM override is clamped to `R`.

## Persistent Volumes (Docker)

| Volume | Mount Point | Contents |
|---|---|---|
| `onx-db-data` | `/app/data/` | SQLite database (`onx.db`) and default local backup storage |
| `onx-server-data` | `/app/data/servers/` | Base Compose server data; DooD replaces the mount with `ONX_HOST_DATA_DIR` |
| `onx-config` | `/app/config/` | `jwt_private_key.pem`, `backup_encryption_key.bin`, `master_kek.key`, `settings.yaml` |

```bash
# Common Docker Compose (DooD) operations
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
docker compose -f docker-compose.yml -f docker-compose.dood.yml down          # Stop while keeping volumes
docker compose -f docker-compose.yml -f docker-compose.dood.yml logs -f       # Tail logs
docker compose -f docker-compose.yml -f docker-compose.dood.yml build && docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
```

## DooD RCON Networking

`DockerProvider` prefers the sibling container IP inspected on the configured bridge and connects to its container RCON port (default `25575`). The code defaults `ONX_DOCKER_NETWORK` to `bridge`; `docker-compose.dood.yml` sets `onx-dood` unless overridden. On native host Docker, or if no usable IP resolves, it uses `127.0.0.1:<host_rcon_port>` instead.

## Database Migrations & Compatibility Floor

**ONX Manager 0.1.0 requires Alembic revision `b1e2100000035`** (enforced fail-closed at startup via `app.core.persistence.db_revision`).

- The Docker startup command and both native installers run `alembic upgrade head` before the app starts. For local backend startup, `launcher.py` and Electron run `app.core.persistence.reconciler`. Backend app startup itself checks the revision; it does not migrate it.
- For manual upgrades, stop the app and use the backend virtual environment:

```bash
cd backend
source .venv/bin/activate
alembic upgrade head
alembic current
```

