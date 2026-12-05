# ADR-0010: Simple and Advanced Server Modes

**Status:** Accepted
**Date:** 2026-11-20
**Author:** ONX Manager Maintainers

## Context

Many operators do not need Git. Operators who manage versioned configuration and isolated branch runtimes need stronger filesystem guarantees.

## Decision

- Default to Simple Mode, which does not create a Git repository. Advanced Mode adds Git-backed versioning and is supported only on POSIX backends.
- Allow live conversion in both directions on supported hosts, with pinned safety backups before changing modes. Import always creates a Simple server; requests to import directly into Advanced Mode are rejected on all hosts.

## Consequences

- Native Windows can run Simple servers or connect remotely to a POSIX panel for Advanced Mode.
- Operators who want versioning on an imported server must convert it after import.
