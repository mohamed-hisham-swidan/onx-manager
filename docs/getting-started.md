# Getting Started

Get ONX Manager up and running in under 5 minutes.

## Prerequisites

- **Docker Engine** (Docker CE on Linux, or **Docker Desktop** on macOS/Windows) — all Minecraft servers run in containers.
  - **Windows:** Requires **Windows 10 22H2 (build `19045+`)** or **Windows 11 23H2 (build `22631+`)** — **Windows LTSC/LTSB** editions are unsupported by Docker Desktop. During Docker Desktop setup, keep the default **Per-user installation** (without Windows Containers), click **Skip** on Docker sign-in, and ensure Docker Desktop is running before starting Minecraft servers.
- **Python 3.12** — provisioned automatically via `uv` when using `install.sh` / `install.ps1`.
- **Node.js 20+** (Node.js 22 LTS recommended) — only needed during installation/builds or development.
- **Git** — required only for Advanced Mode branching and GitHub sync on Linux/macOS (not needed for Windows Simple Mode).

---

## Choose Your Installation Path

### Option A: Docker Compose (Containerized Panel + DooD)

Because ONX Manager launches Minecraft servers inside Docker containers, use the **Docker-outside-of-Docker (`docker-compose.dood.yml`)** override so a containerized panel can spawn sibling Minecraft containers on the host Docker daemon (`docker-compose.yml` alone cannot start Minecraft containers):

**Linux / macOS:**

```bash
git clone https://github.com/mohamed-hisham-swidan/onx-manager.git
cd onx-manager
cp .env.example .env
export ONX_HOST_DATA_DIR="$(pwd)/backend/data/servers"
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
```

**Windows (PowerShell — no Git required):**

```powershell
Invoke-WebRequest -Uri "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/master.zip" -OutFile "onx-manager.zip"
Expand-Archive -Path "onx-manager.zip" -DestinationPath "." -Force
cd onx-manager-master
Copy-Item .env.example .env
$env:ONX_HOST_DATA_DIR = ((Get-Location).Path -replace '\\', '/') + "/backend/data/servers"
docker compose -f docker-compose.yml -f docker-compose.dood.yml up -d
```

Open `http://<your-server-ip>/` (or `http://localhost/`). For VPS/Docker installs, retrieve the **One-Time Setup Token** from `docker compose logs onx-backend` before completing `/setup`. See the [Deployment Guide](DEPLOYMENT.md) for the DooD security model, networking (`onx-dood`), and bare-metal alternatives.

---

### Option B: Standard Installer (`install.sh` / `install.ps1`)

The standard installers provision an isolated **Python 3.12** runtime via `uv`, build the static frontend bundle (`frontend/dist`) so FastAPI serves both the UI and API from a single process, auto-generate `0600` cryptographic keys, and run Alembic migrations.

**Linux / macOS (interactive VPS vs Local choice):**

```bash
git clone https://github.com/mohamed-hisham-swidan/onx-manager.git
cd onx-manager

./install.sh
# Or non-interactively:
./install.sh --mode=vps --port=8000 --yes      # Full server panel + systemd service + onx CLI
./install.sh --mode=local --port=8000 --yes    # Personal machine + ~/.local/bin/onx + desktop icon
```

**Windows (PowerShell — Local Mode, no Git required):**

```powershell
Invoke-WebRequest -Uri "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/master.zip" -OutFile "onx-manager.zip"
Expand-Archive -Path "onx-manager.zip" -DestinationPath "." -Force
cd onx-manager-master
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Append `-InstallDocker` to let `install.ps1` install Docker Desktop if it is not yet installed. Ensure Docker Desktop (default **Per-user installation**, **Skip** sign-in) is running before creating or starting servers.

Once installed, launch or manage ONX Manager using the `onx` CLI:

```bash
onx start     # Start ONX Manager
onx stop      # Stop cleanly
onx restart   # Restart service
onx status    # Show live status and port
onx logs      # Follow service logs
onx open      # Ensure running and open browser UI
onx update    # Pull updates and re-run migrations
```

---

### Option C: Desktop App (`desktop/`)

Run ONX Manager as a native desktop window on **Linux**, **macOS**, or **Windows** with a system tray icon and built-in switcher (`Ctrl+Shift+K`) between your **Local backend** and any **Remote VPS / friend's panel URL**:

- **Remote VPS Mode:** The standalone `.exe` (Windows) or `.AppImage` (Linux) connects to any Remote VPS right out of the box — no local backend installation required.
- **Local Mode:** Requires running the one-time `install.ps1` (Windows) or `install.sh` (Linux/macOS) setup first. If no local backend is installed yet, the launcher shows a first-run setup card with a one-click copyable setup command.
- **Windows SmartScreen:** `v0.1.0` binaries are unsigned, so Windows SmartScreen may prompt on first run (*More info → Run anyway*).

To run or build from source:

```bash
cd desktop
npm install
npm start

# Or from the repository root:
npm run desktop
```

Build native installers (`desktop/dist/`) with `npm run build:linux` (`AppImage`) or `npm run build:win` (Windows NSIS `.exe`). See [`desktop/README.md`](../desktop/README.md).

---

## Manual Developer Setup

If you want hot-reloading backend + Vite dev servers:

- **Python** 3.12 (exact)
- **Node.js** 18+ (Node.js 22 LTS recommended)
- **Git**

```bash
./scripts/bootstrap
python3 launcher.py --dev
```

Or manually in two terminals:

```bash
# Terminal 1 — Backend
cd backend
source .venv/bin/activate
alembic upgrade head
python -m uvicorn app.main:app --reload --port 8000

# Terminal 2 — Frontend
cd frontend
npm run dev
```

Dev UI runs at `http://localhost:5173` (proxying `/api` and `/ws` to `:8000`).

---

## First-Run GUI Onboarding (`/setup`)

A fresh instance starts **uninitialized** — no terminal registration step is needed:

1. Open the panel URL in your browser (or launch the Desktop App):
   - In **`local`** profile on loopback (`127.0.0.1` / `::1`), the dashboard opens directly without a login screen; you will be prompted to set a **Username** and **Password** before enabling any external tunnel or binding to `0.0.0.0`.
   - In **`vps`** profile (or any non-loopback deployment), you are redirected to **`/setup`** to create the **Owner** account (**Username** and **Password**; email is optional).
2. **VPS First-Time Setup Token:** On fresh VPS / non-loopback installs, `/setup` requires a time-limited **One-Time Setup Token** (valid for **30 minutes**; restarting the service regenerates a fresh token if it expires) to prevent unauthorized first-run takeover. Retrieve it on the host via any of:
   ```bash
   onx logs
   # or systemd journal:
   journalctl -u onx-manager -n 40
   # or token file (mode 0600, deleted automatically after setup):
   cat backend/config/.bootstrap_token
   # or Docker Compose:
   docker compose logs onx-backend
   ```
3. Choose the **Access Mode** (fresh **`vps`** installs default to invite-only **`GLOBAL`** mode; **`local`** profile defaults to **`LOCAL`**):
   - **`GLOBAL`** (default on VPS): Public VPS. Registration is invite-only via `/invite/:token` links created by the Owner under **Settings → Invitations**.
   - **`LOCAL`** (default on Local Desktop): Home-lab / LAN.
4. **Create a server** — go to **Servers → Create Server**, pick software (Vanilla, Paper, Purpur, Fabric, Forge, NeoForge, Quilt, or Modpack `.mrpack`/CurseForge `.zip`), and click **Create**.
5. **Install plugins, mods, or modpacks** — open the **Plugins** or **Mods** tab to search Modrinth, pick a version, install dependencies in one click, or upload a `.mrpack` / CurseForge modpack `.zip`. On Linux/macOS Advanced Mode servers, use **Git & Versioning** to test changes on isolated branches and **Change Version** to upgrade with automatic rollback.

![Modrinth plugin and mod install](assets/media/demo-modrinth-install.gif)

6. **Start & share** — start the server from the dashboard, open the live console, or configure **Playit.gg** / **Cloudflare Tunnel** under **Network & Exposure**.

---

## What's Next

| Topic | Document |
|---|---|
| Production deployment, DooD & `systemd` | [Deployment Guide](DEPLOYMENT.md) |
| Local dev loop, preflight & debugging | [Development Guide](DEVELOPMENT.md) |
| Architecture overview | [Architecture](architecture/ARCHITECTURE.md) |
| REST API reference | [API Documentation](API.md) |
| Running tests & CI gates | [Testing Guide](testing.md) |
