# ADR-0010: Simple and Advanced Server Modes

**Status:** Accepted
**Date:** 2026-11-20
**Author:** ONX Manager Maintainers

## Context

Many operators do not need Git. Operators who manage versioned configuration and isolated branch runtimes need stronger filesystem guarantees.

## Decision

- Default to Simple Mode, which does not create a Git repository. Advanced Mode adds Git-backed versioning and is supported only on POSIX backends.
- Allow live conversion in both directions on supported hosts, with pinned safety backups before changing modes. Import always creates a Simple server; requests to import directly into Advanced Mode are rejected on all hosts.
- Check Git prerequisites before Advanced creation or conversion mutates the server. Provisioning can report download progress without holding the create response open; provisioned Modpack servers hand off to the install flow rather than claiming the pack is ready.

## Consequences

- Native Windows can run Simple servers or connect remotely to a POSIX panel for Advanced Mode.
- Operators who want versioning on an imported server must convert it after import.

Saved revisions and live edits are distinct when changing modes; the scheduled preview and conflict contract is in [ADR-0014](0014-modpack-cas-and-clean-replacement.md).
