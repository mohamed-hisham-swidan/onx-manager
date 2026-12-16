# Documentation Index

## Getting Started & Operations

| Document | Purpose |
|---|---|
| [Getting Started](getting-started.md) | First-run instructions for Docker Compose, `install.sh` / `install.ps1`, the Desktop app, and manual development setup. |
| [Deployment Guide](DEPLOYMENT.md) | [Access and first-run matrix](DEPLOYMENT.md#access-and-first-run-matrix), Docker Compose, DooD, bare-metal VPS `systemd`, and database compatibility. |
| [Desktop App Wrapper](../desktop/README.md) | Electron shell with Local Panel controls and Remote VPS connections. |
| [Development Guide](DEVELOPMENT.md) | Local development workflow, `launcher.py`, preflight scripts, and troubleshooting. |
| [Testing Guide](testing.md) | Platform checks, repository invariants and the offline docs-only PR gate. |
| [REST & WebSocket API](API.md) | HTTP and WebSocket behavior, session and API-key auth, and realtime tickets. |
| [Versioning Policy](VERSIONING.md) | SemVer, version propagation and fail-closed database compatibility. |
| [Roadmap](roadmap/README.md) | [v0.1.1 release notes](roadmap/v0.1.1.md) and planned milestones. |
| [Bedrock and Voice Chat design](roadmap/v0.1.2-bedrock-voice-chat-blueprint.md) | Planned for v0.1.2, not available in v0.1.1. |
| [GitHub Sync & Vault design](roadmap/github-sync-and-vault-blueprint.md) | Exploratory architecture for post-v0.1.1 planning; no assigned release. |

---

## Architecture & Design (`architecture/` & `design/`)

| Document | Purpose |
|---|---|
| [System Architecture](architecture/ARCHITECTURE.md) | Modular monolith, runtime boundaries and Simple/Advanced architecture. |
| [Database Architecture](architecture/DATABASE.md) | SQLite schema, Alembic migrations and the pre-backend reconciler. |
| [Security Architecture](architecture/SECURITY.md) | Browser sessions, scoped API keys, WebSocket tickets and runtime authorization. |
| [Frontend Architecture](architecture/FRONTEND.md) | React 19, Tailwind CSS v4, TanStack Query, Zustand, and WebSocket cache bridge. |
| [Server Provisioning](architecture/PROVISIONING.md) | Server creation engine and JAR validation. See also the [software support matrix](architecture/ARCHITECTURE.md#software-support). |
| [Server Lifecycle](architecture/LIFECYCLE.md) | Server status state machine and valid transitions. |
| [Server Providers](architecture/PROVIDERS.md) | Runtime provider architecture and the Docker-only local execution model. |
| [Plugins & Marketplace](architecture/plugins-and-marketplace.md) | Plugin lifecycle, disk reconciliation, and Modrinth catalog integration. |
| [Frontend Design System](design/README.md) | Design system index ([BRAND.md](design/BRAND.md), [TOKENS.md](design/TOKENS.md), [SKINS.md](design/SKINS.md), [PRIMITIVES.md](design/PRIMITIVES.md), [TEMPLATES.md](design/TEMPLATES.md), [MINECRAFT-FLAVOR-GUARDRAILS.md](design/MINECRAFT-FLAVOR-GUARDRAILS.md)). |

---

## Decisions, Findings & Governance (`decisions/`)

| Document | Purpose |
|---|---|
| [Architecture Decision Records](decisions/README.md) | ADRs `0001`–`0023`, with decision status separate from release acceptance. |
| [Contract Ownership](../contracts/README.md) | Live route inventory, operation-event test scope and retired specifications. |
| [Forensic Findings Archive](findings/README.md) | Permanent root-cause records of verified live runtime incidents. |
| [Contributing & Governance](../.github/CONTRIBUTING.md) | Development workflow, quality gates, and project decision/PR process. |

## Current Checkout Facts

The [offline docs gate](testing.md#quality-gates) checks these values against source. They do not describe historical tags.

| Fact | Value |
|---|---|
| Development version | `0.1.1` |
| DB revision floor | `b1e2100000039` |
| HTTP routes | `226` |
| WebSocket routes | `1` |
| Desktop Electron (locked) | `45.6.1` |
| Backend Python requirement | `>=3.12` |
| Frontend jsdom Node engine | `^20.19.0 \|\| ^22.13.0 \|\| >=24.0.0` |
| Native Linux service | `onx-manager.service` |
| Native CLI | `onx` |
