# Deployment Guide

ONX Manager supports three deployment topologies:

1. **Bare-Metal VPS (`./install.sh --mode=vps`)** — Recommended primary VPS model: single-process `systemd` service with direct host Docker access (no Docker socket mounted inside a container)
2. **Docker Compose with DooD (`docker-compose.yml` + `docker-compose.dood.yml`)** — **Required** when running ONX Manager inside Docker so the backend container can create and manage sibling Minecraft containers on the host daemon
3. **Docker Compose UI/API Only (`docker-compose.yml` alone)** — Isolated panel UI/API without Docker socket access (**cannot** create or start Minecraft containers under the Docker-only runtime)

---

## Panel Deployment Profiles (`ONX_DEPLOYMENT_PROFILE`)

`ONX_DEPLOYMENT_PROFILE` controls the panel UX surface (separate from per-server `ServerMode` `simple` vs `advanced`):

| Value | Default In | Behavior |
|---|---|---|
| `vps` | Docker, `./install.sh --mode=vps` | Exposes the full server panel: networking topology, multi-user invitations/RBAC, API keys, full diagnostics, and Advanced GitOps workflows. |
| `local` | `./install.sh --mode=local`, `install.ps1`, Desktop App | Streamlines onboarding (`/setup`), keeps core server controls, console, mods/plugins, and quick sharing (Playit.gg / Cloudflare Tunnel) front-and-center, and collapses VPS-only sections behind an opt-in toggle. |

---

## Option 1: Docker Compose (Containerized Panel + DooD)

### Prerequisites

- **Docker** ≥ 24.0 (with Compose plugin ≥ v2.24 supporting long `env_file` syntax)
- **Git** (optional on Windows — see the ZIP option below)

> [!IMPORTANT]
> **`docker-compose.yml` alone cannot start Minecraft servers.** Because ONX Manager uses a Docker-only runtime for Minecraft servers, `docker-compose.yml` without the DooD override runs the panel UI/API with no Docker socket access. To create and manage Minecraft containers from a containerized ONX panel, you **must** combine it with `docker-compose.dood.yml`.

**Linux / macOS:**

```bash
git clone https://github.com/mohamed-hisham-swidan/onx-manager.git
cd onx-manager
cp .env.example .env
# ONX_HOST_DATA_DIR is required by docker-compose.dood.yml (no default)
export ONX_HOST_DATA_DIR="$(pwd)/backend/data/servers"
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
```

**Windows (PowerShell — no Git required):**

```powershell
Invoke-WebRequest -Uri "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/master.zip" -OutFile "onx-manager.zip"
Expand-Archive -Path "onx-manager.zip" -DestinationPath "." -Force
cd onx-manager-master
Copy-Item .env.example .env
# Use forward slashes for the absolute host path on Docker Desktop (WSL2)
$env:ONX_HOST_DATA_DIR = ((Get-Location).Path -replace '\\', '/') + "/backend/data/servers"
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
```

Verify health and retrieve the **One-Time Setup Token** before opening `/setup`:

```bash
docker compose ps
curl http://localhost:8000/health
curl http://localhost:80/
docker compose logs onx-backend
```

### Standard `docker-compose.yml` vs `docker-compose.dood.yml`

| Feature | `docker-compose.yml` (UI/API Only) | `docker-compose.yml` + `docker-compose.dood.yml` (DooD — Required to Run Servers) |
|---|---|---|
| **Use Case** | Isolated panel UI/API only (**cannot** create or start Minecraft containers) | Containerized panel spawning and managing sibling Minecraft & Branch Runtime containers on host Docker |
| **Socket Access** | None (isolated) | Mounts `/var/run/docker.sock` (`user: root`) |
| **Server Data & Host State** | Named volume `onx-server-data` | Required host bind mount `${ONX_HOST_DATA_DIR}` (no default); `/app/data/host-state` automatically aligns to `${ONX_HOST_DATA_DIR}/../host-state` (overridable via `ONX_HOST_STATE_HOST_DIR`) |
| **RCON Networking** | Compose default network only | Shared `onx-dood` bridge network (`ONX_DOCKER_NETWORK`, default `onx-dood`) attaching `onx-backend` and sibling Minecraft containers |
| **Security Footprint** | Least-privilege non-root container | **Opt-in root-equivalent host Docker access** — see security caution below |

---

## Option 2: Bare-Metal VPS (`./install.sh --mode=vps`)

For Ubuntu/Debian/Fedora/Arch VPS hosts where you want zero container overhead for the panel itself and direct host Docker access for Minecraft servers:

```bash
curl -fsSL https://raw.githubusercontent.com/mohamed-hisham-swidan/onx-manager/master/install.sh | bash -s -- --mode=vps --yes
```

What this configures automatically:
- Isolated **Python 3.12** virtual environment via `uv` (`backend/.venv`)
- Compiled production SPA (`frontend/dist`) served directly by FastAPI on a single port (`ONX_STATIC_DIR`) — no Nginx or Node.js daemon needed
- Auto-generated `0600` secrets in `backend/config/`: `jwt_private_key.pem`, `backup_encryption_key.bin`, and `master_kek.key`
- Database schema migrated to head (`alembic upgrade head`)
- Enabled `systemd` unit (`onx-manager.service`) + `onx` CLI (`onx start|stop|restart|status|logs|update`)

Put Nginx, Caddy, or a Cloudflare Tunnel in front of port `8000` for HTTPS in production, or configure **Playit.gg**, **Cloudflare Tunnels**, or **UPnP** for Minecraft servers directly from the panel's **Network & Exposure** tab.

![Playit.gg and network exposure setup](assets/media/exposure-tunnels.png)

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `ONX_DEPLOYMENT_PROFILE` | `vps` | Panel UI profile (`vps` or `local`) |
| `ONX_PANEL_PORT` / `ONX_API_PORT` | `80` / `8000` | Host port mappings used by `docker-compose.yml` |
| `ONX_PANEL_BIND_HOST` / `ONX_PANEL_BIND_PORT` | `127.0.0.1` (`0.0.0.0` in Docker/VPS) / `8000` | Uvicorn bind address and port |
| `ONX_STATIC_DIR` | *(auto-detects `frontend/dist`)* | Built SPA path for single-process serving (`off` disables static serving) |
| `ONX_DATABASE_URL` | `sqlite+aiosqlite:///data/onx.db` (`/app/data/onx.db` in Docker) | SQLite or PostgreSQL (`postgresql+asyncpg://...`) URL |
| `ONX_JWT_PRIVATE_KEY` / `ONX_JWT_PRIVATE_KEY_PATH` | *(auto-generated `0600`)* | RSA private key for JWT signing; auto-created on first boot if omitted |
| `ONX_BACKUP_ENCRYPTION_KEY_PATH` | `config/backup_encryption_key.bin` *(auto-generated `0600`)* | 32-byte AES key for Encrypted backup encryption |
| `ONX_MASTER_KEK` / `ONX_MASTER_KEK_FILE` | *(auto-generated `0600` at `config/master_kek.key` on POSIX)* | 256-bit Master KEK for live-state state snapshots and secret vault |
| `ONX_HOST_DATA_DIR` | *(required for DooD; no default)* | Absolute host path for sibling Minecraft container volume mounts in `docker-compose.dood.yml` |
| `ONX_HOST_STATE_HOST_DIR` | `${ONX_HOST_DATA_DIR}/../host-state` *(in DooD)* | Optional override for the host path bind-mounted to `/app/data/host-state` |
| `ONX_DOCKER_NETWORK` | `bridge` (`onx-dood` in DooD) | Shared Docker bridge network attached to `onx-backend` and sibling Minecraft containers for RCON reachability |
| `ONX_BOOTSTRAP_TOKEN` / `ONX_BOOTSTRAP_TOKEN_TTL_SECONDS` | *(auto-generated)* / `1800` | Optional pre-set One-Time Setup Token (e.g. in `.env` for automated VPS/Docker bootstrap) and token TTL in seconds (default 30 minutes) |
| `ONX_CURSEFORGE_API_KEY` | *(unset)* | Optional CurseForge API key (can also be set in Settings UI) |
| `ONX_HOST_RAM_RESERVE_MB` / `ONX_HOST_CPU_RESERVE` | *(profile-derived)* | Override OS RAM reserve (MB) and CPU core reserve (`local` defaults to at least `4096 MB` / `25%` RAM; `vps` to `1024 MB` / `15%` RAM) |
| `ONX_DEBUG` / `ONX_LOG_LEVEL` | `false` / `INFO` | Debug flag and logging verbosity |

> **Important Security Note on Auto-Generated Keys:** On first boot, ONX Manager generates `jwt_private_key.pem`, `backup_encryption_key.bin`, and (on POSIX) `master_kek.key` with strict `0600` permissions if not already configured. Always back up `onx-config` (Docker volume) or `backend/config/` — losing `backup_encryption_key.bin` or `master_kek.key` makes existing encrypted backups/snapshots unrecoverable.

---

## Persistent Volumes (Docker)

| Volume | Mount Point | Contents |
|---|---|---|
| `onx-db-data` | `/app/data/` | SQLite database (`onx.db`) |
| `onx-server-data` | `/app/data/servers/` | Minecraft server files (worlds, JARs, plugins) |
| `onx-config` | `/app/config/` | `jwt_private_key.pem`, `backup_encryption_key.bin`, `master_kek.key`, `settings.yaml` |

```bash
# Common Docker Compose (DooD) operations
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
docker compose -f docker-compose.yml -f docker-compose.dood.yml down          # Stop while keeping volumes
docker compose -f docker-compose.yml -f docker-compose.dood.yml logs -f       # Tail logs
docker compose -f docker-compose.yml -f docker-compose.dood.yml build && docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
```

---

## First-Boot Owner Bootstrap (`/setup`)

- In **`vps`** profile (or any non-loopback deployment), every fresh deployment starts uninitialized, defaults to invite-only **`GLOBAL`** mode, and redirects browser visitors to `/setup`.
- **One-Time Setup Token:** Fresh VPS / Docker deployments require a time-limited **One-Time Setup Token** (valid for **30 minutes** by default; restarting the backend regenerates a fresh token if expired). Retrieve it from `docker compose logs onx-backend` (Docker), `onx logs` / `journalctl -u onx-manager -n 40` (bare-metal), or `backend/config/.bootstrap_token`, or pre-set `ONX_BOOTSTRAP_TOKEN` in `.env` before first boot.
- In **`local`** profile bound strictly to loopback (`127.0.0.1` / `::1`), `auth_mode` starts as `local_zero_login` (non-loopback requests or spoofed `X-Forwarded-For`/`Host` headers fail closed with `401`). External tunnels and non-loopback binding return `403 PASSWORD_REQUIRED_FOR_EXPOSURE` until credentials are set via `POST /api/v1/setup/credentials` or the UI exposure modal.

You can bootstrap a `vps` instance in the browser GUI (recommended) or via API:

```bash
curl -s http://localhost:8000/api/v1/setup/status
# {"initialized":false,"access_mode":"LOCAL","user_count":0,"version":"0.1.0","advanced_mode_enabled":true,"deployment_profile":"vps","password_configured":false,"auth_mode":"jwt","bootstrap_token_required":true}

curl -X POST http://localhost:8000/api/v1/setup/bootstrap \
  -H "Content-Type: application/json" \
  -d '{
    "username": "admin",
    "password": "a-strong-password",
    "access_mode": "GLOBAL",
    "bootstrap_token": "<one-time-setup-token>"
  }'
```

---

## Database Migrations & Compatibility Floor

**ONX Manager 0.1.0 requires Alembic revision `b1e2100000035`** (enforced fail-closed at startup via `app.core.persistence.db_revision`).

- Docker entrypoint and `./install.sh` run `alembic upgrade head` automatically.
- For manual upgrades:

```bash
cd backend
alembic upgrade head
alembic current
```

---

## Docker-outside-of-Docker (DooD) Details

`docker-compose.dood.yml` handles three requirements for containerized server management:

1. **Required Host Servers Path (`ONX_HOST_DATA_DIR`):** Has **no default** — Compose fails fast unless `ONX_HOST_DATA_DIR` is set to an absolute host path so sibling Minecraft containers mount valid host directories.
2. **Automatic Host-State Alignment:** Bind-mounts `${ONX_HOST_DATA_DIR}/../host-state` into `/app/data/host-state` automatically (optionally overridable via `ONX_HOST_STATE_HOST_DIR`).
3. **Shared RCON Bridge Network (`ONX_DOCKER_NETWORK`):** Attaches `onx-backend` and every spawned Minecraft container to the shared `onx-dood` bridge network (default `onx-dood`, overridable via `ONX_DOCKER_NETWORK`) so the containerized backend can reach Minecraft containers over RCON.

```bash
git clone https://github.com/mohamed-hisham-swidan/onx-manager.git
cd onx-manager
cp .env.example .env

# Required: export the absolute host path for sibling Minecraft container mounts
# (/app/data/host-state aligns automatically to ${ONX_HOST_DATA_DIR}/../host-state)
export ONX_HOST_DATA_DIR="$(pwd)/backend/data/servers"
# Optional overrides:
# export ONX_HOST_STATE_HOST_DIR="$(pwd)/backend/data/host-state"
# export ONX_DOCKER_NETWORK="onx-dood"

docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d

# Read the One-Time Setup Token (or pre-set ONX_BOOTSTRAP_TOKEN in .env)
docker compose logs onx-backend
```

Open `http://<your-server-ip>/` (or `http://localhost/`) and paste the One-Time Setup Token to complete the `/setup` Owner wizard.

> [!CAUTION]
> **Host Privilege Escalation Risk:** Mounting `/var/run/docker.sock` grants the backend container root-equivalent access to the host Docker daemon. Never expose a DooD instance directly to untrusted networks without TLS, strong auth, and strict firewall rules. For native VPS installations, `./install.sh --mode=vps` avoids Docker socket forwarding altogether.

On Windows with Docker Desktop (WSL2 backend), ensure Linux containers mode is enabled, download the repository ZIP if Git is not installed, and set `ONX_HOST_DATA_DIR` using forward slashes (e.g. `D:/onx-manager/backend/data/servers` or `/mnt/d/onx-manager/backend/data/servers`).
