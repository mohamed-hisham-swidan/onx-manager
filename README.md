<div align="center">

<img src="docs/assets/logo.png" alt="ONX Manager" width="64" height="64" />

# ONX Manager

**Self-hosted Minecraft server panel for Docker.**

Run Minecraft servers in containers, manage plugins, mods, and modpacks, and test server-version changes with compatibility checks and rollback tooling.

<p align="center">
  <a href="https://github.com/mohamed-hisham-swidan/onx-manager/releases"><img src="https://img.shields.io/badge/v0.1.0-0ea5e9?style=flat&logo=git&logoColor=white" alt="v0.1.0" /></a>&nbsp;&nbsp;<a href="https://github.com/mohamed-hisham-swidan/onx-manager/actions/workflows/ci-linux.yml"><img src="https://img.shields.io/github/actions/workflow/status/mohamed-hisham-swidan/onx-manager/ci-linux.yml?style=flat&logo=githubactions&logoColor=white&label=Tests" alt="Tests" /></a>&nbsp;&nbsp;<a href="#quick-start"><img src="https://img.shields.io/badge/Docker-2496ED?style=flat&logo=docker&logoColor=white" alt="Docker" /></a>&nbsp;&nbsp;<a href="LICENSE"><img src="https://img.shields.io/badge/AGPL--3.0-663399?style=flat&logo=gnu&logoColor=white" alt="AGPL-3.0" /></a>&nbsp;&nbsp;<a href="https://discord.gg/8AfQMv4CH"><img src="https://img.shields.io/badge/Discord-5865F2?style=flat&logo=discord&logoColor=white" alt="Discord" /></a>
</p>

![ONX Manager Dashboard](docs/assets/media/hero-dashboard.png)

</div>

---

## What It Does

These features describe the current development branch. The quick start below installs the latest tagged release; see the [changelog](CHANGELOG.md#unreleased) for unreleased changes.

- **Simple Mode & Git & Versioning**: Start in Simple Mode, or switch to Advanced Mode on Linux to test config and plugin changes on isolated Git branches before going live.
- **Change Version**: Checks compatibility and requires a verified recovery artifact before changing the live server. Keep an independent backup. See the [software support matrix](docs/architecture/ARCHITECTURE.md#software-support) for supported loaders.
- **Plugins, Mods & Modpacks**: Browse add-ons and create a server from a Modrinth pack or a local archive. Installing into an existing server is a separate action; selecting a pack for inspection does not install it.
- **Network Exposure**: Panel access and Minecraft exposure are separate. The panel needs credentials before external exposure; turning off managed game exposure does not unpublish Docker ports.
- **Backups & Desktop**: Schedule backups, use local or S3 archive storage, and start a Local Panel or connect to a Remote VPS with the isolated [Electron app](desktop/README.md).

> **Security:** Role and credential controls do not protect host ports published directly. See [remote ingress](docs/DEPLOYMENT.md#remote-panel-ingress), the [DooD socket warning](docs/DEPLOYMENT.md#option-2-docker-compose-with-dood), and the [Security Policy](.github/SECURITY.md).

### In Action

**Live Console & Metrics**

![Live Console and Metrics](docs/assets/media/demo-console-metrics.gif)

**Change Version & Automatic Rollback**

![Change Version and Automatic Rollback](docs/assets/media/demo-safe-upgrade.gif)

**Modrinth Marketplace Install**

![Modrinth Marketplace Install](docs/assets/media/demo-modrinth-install.gif)

**Network & Public Exposure**

![Network and Public Exposure](docs/assets/media/exposure-tunnels.png)

---

## Quick Start

1. **Native installer (recommended).** Install and start Docker, then use the tagged release:

   ```bash
   git clone --branch v0.1.0 --depth 1 https://github.com/mohamed-hisham-swidan/onx-manager.git
   cd onx-manager
   ./install.sh
   ```

   On Windows, see [Docker Desktop setup](docs/getting-started.md#windows-docker-desktop), extract the [`v0.1.0` ZIP](https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/tags/v0.1.0.zip), and run `powershell -ExecutionPolicy Bypass -File .\install.ps1` from `onx-manager-0.1.0`.

2. **Docker Compose with DooD.** Follow the [Compose setup and socket warning](docs/DEPLOYMENT.md#option-2-docker-compose-with-dood). The Compose service name for logs is `backend` (`docker compose logs backend`; use both Compose files for DooD).

3. **Desktop App.** The [desktop app](desktop/README.md) connects to a Remote VPS or starts a separately installed Local Panel.

See [Getting Started](docs/getting-started.md) for prerequisites and [Access and First Run](docs/DEPLOYMENT.md#access-and-first-run-matrix) for setup tokens, bind addresses, and panel URLs.

---

## Platform Support & Roadmap

- **Linux:** Native Docker Engine; Simple Mode and Advanced Mode (Git & Versioning).
- **Native Windows:** Docker Desktop with WSL 2 and Linux containers; Simple Mode. A Windows desktop client can manage a remote Linux panel in Advanced Mode.
- **Compose / macOS:** DooD is opt-in. See [Deployment](docs/DEPLOYMENT.md) for the Linux reference topology and platform validation limits. A macOS source path is not a verified or signed release.

---

## Architecture

ONX Manager is a FastAPI modular monolith with SQLite and an in-process task queue. The native install serves the React SPA from the backend; the Electron shell is optional. Minecraft servers run in Docker containers managed by the host daemon. Stopping the panel normally leaves games running; use **Safe Drain / Stop All** for a planned game shutdown.

See [Architecture Overview](docs/architecture/ARCHITECTURE.md) for the runtime topology and module boundaries.

---

## Development & Testing

```bash
./scripts/bootstrap && backend/.venv/bin/python launcher.py --dev --profile local
```

For manual setup, `launcher.py` options, CI quality gates, and test suites, see the [Development Guide](docs/DEVELOPMENT.md) and [Testing Guide](docs/testing.md).

---

## Documentation

Full documentation index: [docs/README.md](docs/README.md)

- [Getting Started](docs/getting-started.md) · [Deployment Guide](docs/DEPLOYMENT.md) · [Development Guide](docs/DEVELOPMENT.md)
- [Desktop Wrapper](desktop/README.md) · [API Reference](docs/API.md) · [Testing Guide](docs/testing.md)
- [Architecture](docs/architecture/ARCHITECTURE.md) · [Database](docs/architecture/DATABASE.md) · [Security](docs/architecture/SECURITY.md)
- [Contributing](.github/CONTRIBUTING.md) · [Code of Conduct](.github/CODE_OF_CONDUCT.md) · [Security Policy](.github/SECURITY.md) · [Changelog](CHANGELOG.md)

## Community & Support

- **Discord:** Join the [ONX Manager Discord](https://discord.gg/8AfQMv4CH) for help, feedback, and release updates.
- **Issues & Feature Requests:** Open an issue on [GitHub Issues](https://github.com/mohamed-hisham-swidan/onx-manager/issues).
- **Contributing:** See [CONTRIBUTING.md](.github/CONTRIBUTING.md) and our [Code of Conduct](.github/CODE_OF_CONDUCT.md).

## License

GNU AGPL-3.0-only (AGPL-3.0) — see [LICENSE](LICENSE).
