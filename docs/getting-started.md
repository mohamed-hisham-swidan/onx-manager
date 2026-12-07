# Getting Started

The install commands below use the `v0.1.0` release. For changes in the current development branch, see the [unreleased changelog](../CHANGELOG.md#unreleased).

## Prerequisites

- **Docker** — Docker Engine on Linux, or Docker Desktop on macOS/Windows. Minecraft servers always run in containers.
- **Python 3.12** — provisioned by the native installers via `uv`.
- **Node.js 20+** — Node.js 22 LTS is recommended. Locked frontend test dependencies require `^20.19.0 || ^22.13.0 || >=24.0.0`.
- **Git** — needed for the clone commands below and for Advanced Mode; the Windows ZIP installer does not require it.

Current native installers provision portable Node.js 22 LTS if system Node.js is missing or too old. For the tagged release below, install Node.js 22 LTS first if the system Node.js does not meet the build requirement.

### Windows Docker Desktop

See [Docker's Windows requirements](https://docs.docker.com/desktop/setup/install/windows-install/): Windows 10 22H2 (build `19045`) or Windows 11 23H2 (build `22631`) or newer, subject to Docker's supported editions and Windows servicing policy. Use **Per-user installation** with WSL 2 and Linux containers, **Skip** sign-in if prompted, and start Docker Desktop before creating Minecraft servers.

---

## Choose Your Installation Path

### Option 1: Native Installer (Recommended)

The installers provision dependencies, build the frontend, and migrate the database before startup. Use the release checkout rather than piping a script that fetches the default branch.

**Linux / macOS:**

```bash
git clone --branch v0.1.0 --depth 1 https://github.com/mohamed-hisham-swidan/onx-manager.git
cd onx-manager
./install.sh
# Or select a profile explicitly, e.g. ./install.sh --mode=vps --yes
```

Bare `./install.sh` prompts for the deployment profile (default: `vps`). With `--yes` or no usable terminal, it selects `vps` unless you pass `--mode`.

**Windows (PowerShell; Local Mode by default):**

```powershell
Invoke-WebRequest -Uri "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/tags/v0.1.0.zip" -OutFile "onx-manager.zip"
Expand-Archive -Path "onx-manager.zip" -DestinationPath "."
cd onx-manager-0.1.0
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Add `-InstallDocker` to let the installer attempt Docker Desktop installation when it is missing. Reopen your terminal if `onx` is not yet on `PATH`.

On current builds, the native installers update progress on one line in an interactive terminal. Use `--verbose` on Linux/macOS or `-VerboseOutput` on Windows to stream full command output. The Windows installer creates an **ONX Manager (Web)** browser shortcut.

**`onx` quick reference:** `onx start`, `onx stop`, `onx restart`, `onx status`, `onx logs`, and `onx open`. Linux/macOS also provide `onx update` and `onx version`; see [Upgrading](DEPLOYMENT.md#upgrading).

### Option 2: Docker Compose with DooD

Compose builds the panel from source; `v0.1.0` does not publish a prebuilt panel image. The base Compose file alone cannot start Minecraft servers. Start from the tagged clone or extracted ZIP above.

> [!CAUTION]
> The DooD override mounts `/var/run/docker.sock`, giving the backend container root-equivalent access to the host. Prefer the native installer unless you explicitly need a containerized panel.

On first setup, add `ONX_HOST_DATA_DIR` once to `.env` using the absolute path to `backend/data/servers`. The snippets set it when creating `.env`; if `.env` already exists, set or update that entry directly.

**Linux / macOS:**

```bash
if [ ! -f .env ]; then
  cp .env.example .env
  printf 'ONX_HOST_DATA_DIR="%s/backend/data/servers"\n' "$PWD" >> .env
fi
mkdir -p backend/data/servers
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d --build
```

**Windows (PowerShell, Docker Desktop with Linux containers):**

```powershell
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    $ServersDir = ((Get-Location).Path -replace '\\', '/') + '/backend/data/servers'
    Add-Content -Path .env -Value ('ONX_HOST_DATA_DIR="{0}"' -f $ServersDir)
}
New-Item -ItemType Directory -Force -Path backend/data/servers | Out-Null
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d --build
```

See [Deployment](DEPLOYMENT.md#option-2-docker-compose-with-dood) for health checks and setup logs.

### Option 3: Desktop App

Use the Linux `.AppImage` or Windows `.exe` from the [release](https://github.com/mohamed-hisham-swidan/onx-manager/releases/tag/v0.1.0). On macOS, run Electron from source. **Remote VPS** needs only a panel URL. **Local Panel** needs a native install; if it’s missing, the launcher shows a one-time setup command with **Copy Command**.

In the current desktop launcher, **Start Local Panel automatically** is on by default and remembers your choice. **Stop** cancels startup or stops the Local Panel from the launcher, so you can switch to **Remote VPS**. See [Desktop App](../desktop/README.md) for commands and packaging.

---

## Manual Developer Setup

For backend reload and Vite hot updates, install the prerequisites above and run from the repository root:

```bash
./scripts/bootstrap
backend/.venv/bin/python launcher.py --dev --profile local
```

`--dev` does not override `ONX_DEPLOYMENT_PROFILE`. Pass `--profile local` for loopback `local_zero_login` on a fresh, passwordless instance; without a configured profile, the backend defaults to `vps`.

For two terminals, run `./scripts/bootstrap` first: it creates `backend/.venv`, installs backend and frontend dependencies, and applies database migrations. Then run:

```bash
# Terminal 1 — Backend
cd backend
source .venv/bin/activate
ONX_DEPLOYMENT_PROFILE=local python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --loop asyncio

# Terminal 2 — Frontend
cd frontend
npm run dev
```

Dev UI runs at `http://localhost:5173` (proxying `/api` and `/ws` to `:8000`).

---

## First-Run GUI Onboarding (`/setup`)

Use the [access and first-run matrix](DEPLOYMENT.md#access-and-first-run-matrix) to find the panel URL and determine whether `/setup` needs a One-Time Setup Token. On remote deployments, put HTTPS or an SSH tunnel in place **before** submitting the Owner password.

`LOCAL` access mode allows open self-registration as a `viewer`. An explicitly selected `vps` profile or a non-loopback bind defaults to invite-only `GLOBAL`. These access modes are separate from how users authenticate.

1. Complete first-run setup, if prompted. [Setup token locations](DEPLOYMENT.md#one-time-setup-token) include native and Compose logs.
2. In **Servers → Create Server**, choose software from the [support matrix](architecture/ARCHITECTURE.md#software-support). Forge creation supports Minecraft 1.17.1–1.20.1. For a pack, choose **Modpack**, then select a Modrinth pack or drop in a local `.mrpack` or CurseForge `.zip`. You must install the pack to finish this creation path. If Forge or NeoForge is still provisioning, the installer opens when provisioning completes.
3. Browse the global Marketplace’s **Plugins**, **Mods**, and **Modpacks** tabs. Install plugins and mods on a compatible server, or install a Modrinth modpack directly into a new server. Modpack installation requires a POSIX host.

![Modrinth plugin and mod install](assets/media/demo-modrinth-install.gif)

4. Start the server, open its live console, or configure Playit.gg or Cloudflare Tunnel under **Network & Exposure**.

---

## What's Next

| Topic | Document |
|---|---|
| Production deployment, DooD & `systemd` | [Deployment Guide](DEPLOYMENT.md) |
| Local dev loop, preflight & debugging | [Development Guide](DEVELOPMENT.md) |
| Architecture overview | [Architecture](architecture/ARCHITECTURE.md) |
| REST API reference | [API Documentation](API.md) |
| Running tests & CI gates | [Testing Guide](testing.md) |
