# ONX Manager — Public Roadmap

The current release is **v0.1.1**. See the [release notes](v0.1.1.md) for included behavior and known limitations. Later milestones are proposals.

## How releases are tracked

Each upcoming milestone gets its own dedicated file in this folder once its scope begins taking shape. This page is the stable hub that indexes every release and milestone.

## Release & milestone index

| Version | Status | Highlights |
|---|---|---|
| `v0.1.0` | Tagged baseline | See the [changelog](../../CHANGELOG.md) for release notes and [Architecture](../architecture/ARCHITECTURE.md) for supported workflows. |
| [`v0.1.1`](v0.1.1.md) | Released | Branch Console, isolated telemetry, restart synchronization, crash recovery and exposure handling. |
| [`v0.1.2`](v0.1.2.md) | Planned | Windows Simple Mode parity (Change Version & Modpacks), opt-in automatic updates, standard OS directory layout, [Bedrock and Voice Chat](v0.1.2-bedrock-voice-chat-blueprint.md), playit.gg & DooD exposure overhaul, plugin presets, archive-based server creation, commit graph, operation history, native file drag-out, and host resource defaults. |
| [Post-`v0.1.1`](v0.1.1.md#planned-for-future-releases-post-v011) | Planned; unscheduled | WebAuthn passkeys, break-glass account recovery, resumable uploads, managed proxies, and opt-in online backups. |

## Planned Findings & Architecture Blueprints

- [Bedrock and Voice Chat](v0.1.2-bedrock-voice-chat-blueprint.md) — companion services and networking planned for `v0.1.2`.
- [GitHub Sync & Vault](./github-sync-and-vault-blueprint.md) — pre-release findings will shape future milestones when post-`v0.1.1` work opens. No release is assigned.

## Contribute / shape the roadmap

Found a bug or want to request a feature? Open a GitHub issue. Reliability and [release gate](v0.1.1.md#release-gate) regressions take priority over optional scope.
