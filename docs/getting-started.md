# Getting Started

Use a source checkout or extracted source archive for **v0.1.1**. Run the commands below from its root. Check `backend/pyproject.toml` for the application version; do not assume the default branch matches a release. See the [release notes](roadmap/v0.1.1.md).

## Prerequisites

- **Docker** — Docker Engine on Linux or Docker Desktop on macOS or Windows (WSL 2, Linux containers). Simple Mode is cross-platform. Git-backed Advanced Mode requires a POSIX backend. See [Deployment](DEPLOYMENT.md) for platform and DooD limits.
- **Python 3.12** — provisioned by the native installers via `uv`.
- **Node.js** — use Node 22.13+ within 22.x (or Node 20.19+ within 20.x); see [development prerequisites](DEVELOPMENT.md#prerequisites).
- **Git** — required for Advanced Mode. A source archive suffices for a Simple Mode install.

The installers can provision portable Node 22. If npm and Node 20+ are already available, check the exact version first: a major-version check alone does not establish compatibility.

### Windows Docker Desktop

See [Docker's Windows requirements](https://docs.docker.com/desktop/setup/install/windows-install/): Windows 10 22H2 (build `19045`) or Windows 11 23H2 (build `22631`) or newer, subject to Docker's supported editions and Windows servicing policy. Use **Per-user installation** with WSL 2 and Linux containers, **Skip** sign-in if prompted, and start Docker Desktop before creating Minecraft servers.

---

## Choose Your Installation Path

### Option 1: Native Installer (Recommended)

The installers provision dependencies, build the frontend, and migrate the database before startup. Use the release checkout rather than piping a script that fetches the default branch.

**Linux / macOS (Bash):**

Try it locally (no HTTPS or SSH tunnel needed):

```bash
./install.sh --mode=local && ~/.local/bin/onx open   # opens http://127.0.0.1:8000
```

Deploy to a VPS (`systemd` + setup token + HTTPS/tunnel):

```bash
./install.sh --mode=vps
```

Bare `./install.sh` prompts for the deployment profile (default: `vps`). With `--yes` or no usable terminal, it selects `vps` unless you pass `--mode`.

**Windows (PowerShell; Local Mode by default):**

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Add `-InstallDocker` to let the installer attempt Docker Desktop installation when it is missing. Reopen your terminal if `onx` is not yet on `PATH`.

On current builds, the native installers update progress on one line in an interactive terminal. Use `--verbose` on Linux/macOS or `-VerboseOutput` on Windows to stream full command output. The Windows installer creates an **ONX Manager (Web)** browser shortcut.

**`onx` quick reference:** `onx start`, `stop`, `restart`, `status`, `logs`, and `open`. The current native shims also support staged `onx update` commands; see [Upgrading](DEPLOYMENT.md#upgrading).

### Option 2: Docker Compose with DooD

Compose builds the panel from this source tree. The base Compose file alone cannot start Minecraft servers.

> [!CAUTION]
> The DooD override mounts `/var/run/docker.sock`, giving the backend container root-equivalent access to the host. Prefer the native installer unless you explicitly need a containerized panel.

On first setup, add `ONX_HOST_DATA_DIR` once to `.env` using the absolute path to `backend/data/servers`. The snippets set it when creating `.env`; if `.env` already exists, set or update that entry directly.

**Linux (reference DooD setup):**

```bash
if [ ! -f .env ]; then
  cp .env.example .env
  printf 'ONX_HOST_DATA_DIR="%s/backend/data/servers"\n' "$PWD" >> .env
fi
mkdir -p backend/data/servers
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d --build
```

**Windows (Docker Desktop with Linux containers; DooD bind/network parity unverified):**

```powershell
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    $ServersDir = ((Get-Location).Path -replace '\\', '/') + '/backend/data/servers'
    Add-Content -Path .env -Value ('ONX_HOST_DATA_DIR="{0}"' -f $ServersDir)
}
New-Item -ItemType Directory -Force -Path backend/data/servers | Out-Null
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d --build
```

Open the frontend publish (port `80` by default). The raw backend API is private. See [Deployment](DEPLOYMENT.md#option-2-docker-compose-with-dood) for health checks, logs and the diagnostic override.

### Option 3: Desktop App

Use the [desktop build instructions](../desktop/README.md) for your checkout. Linux uses an AppImage and Windows an `.exe`. macOS has a source path, not a guaranteed signed release. **Remote VPS** needs the protected panel’s root URL. **Local Panel** needs a native install.

In the current desktop launcher, **Start Local Panel automatically** is on by default and remembers your choice. Closing the window or switching to **Remote VPS** keeps the Local Panel running in the background; use **Stop Panel** on the launcher or **Stop Local Panel and Quit** in the system tray to shut it down explicitly. See [Desktop App](../desktop/README.md) for commands and packaging.

---

## Manual Developer Setup

Follow the [Development Guide](DEVELOPMENT.md#quick-start-automated) for the launcher, Windows helpers, and two-terminal setup. For frontend work, open Vite (default `http://localhost:5173`), which proxies API and WebSocket requests to the active backend.

---

## First-Run GUI Onboarding (`/setup`)

Use the [access and first-run matrix](DEPLOYMENT.md#access-and-first-run-matrix) to find the panel URL and determine whether `/setup` needs a One-Time Setup Token. Configure [protected ingress](DEPLOYMENT.md#remote-panel-ingress) **before** submitting the Owner password remotely.

`LOCAL` access mode allows open self-registration as a `viewer`. An explicitly selected `vps` profile or a non-loopback bind defaults to invite-only `GLOBAL`. These access modes are separate from how users authenticate.

1. Complete first-run setup, if prompted. [Setup token locations](DEPLOYMENT.md#one-time-setup-token) include native and Compose logs.
2. In **Servers → Create Server**, choose software from the [support matrix](architecture/ARCHITECTURE.md#software-support). Forge creation supports Minecraft 1.17.1–1.20.1. On POSIX hosts (Linux/macOS), you can also choose **Modpack**, then select a Modrinth pack or drop in a local `.mrpack` or CurseForge `.zip` (Modpacks and Change Version are POSIX-only in `v0.1.1` and planned for native Windows in `v0.1.2`). You must install the pack to finish this creation path. If Forge or NeoForge is still provisioning, the installer opens when provisioning completes.
3. Browse the global Marketplace’s **Plugins**, **Mods**, and **Modpacks** tabs. Install plugins and mods on a compatible server, or install a Modrinth modpack directly into a new server. Modpack installation requires a POSIX host.
4. Start the server, open its live console, or configure Playit.gg or Cloudflare Tunnel under **Network & Exposure**.

![Live server console, public connection, and telemetry](assets/media/a440fce1-3a6a-4eb3-97f2-84246389f339.png)

### Things to Know in `v0.1.1`

- **Docker-only runtime:** Every managed Minecraft server runs in a hardened Docker container.
- **Platform scope:** Simple Mode runs on Linux, Windows, and macOS; Git-backed Advanced Mode, Change Version, and Modpack installs require a POSIX backend.
- **Networking & backups:** Non-loopback browser sign-in requires HTTPS. Companion ports bind 1:1 on the host; full GeyserMC (NetherNet) and Simple Voice Chat support is planned for [v0.1.2](roadmap/v0.1.2.md). External plugin SQL databases are outside backup scope. See [v0.1.1 known limitations](roadmap/v0.1.1.md#things-to-know--known-limitations) for the complete list.

---

## What's Next

| Topic | Document |
|---|---|
| Production deployment, DooD & `systemd` | [Deployment Guide](DEPLOYMENT.md) |
| Local dev loop, preflight & debugging | [Development Guide](DEVELOPMENT.md) |
| Architecture overview | [Architecture](architecture/ARCHITECTURE.md) |
| REST API reference | [API Documentation](API.md) |
| Running tests & CI gates | [Testing Guide](testing.md) |
