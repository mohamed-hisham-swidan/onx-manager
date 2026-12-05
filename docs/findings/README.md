# Forensic Engineering Findings

This directory preserves verified forensic root-cause investigations from live runtime incidents as permanent engineering history. Each finding records the observed symptom, live runtime evidence, exact root-cause chain (`file:line`), surgical fix, verification gates, and linked Architecture Decision Record (ADR).

| Date | Incident | Severity | Linked ADR |
|---|---|---|---|
| 2026-12-02 | [Playit.gg Re-Enable `uvloop` `SIGABRT` Crash & Electron Recovery](2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md) | P0 | [ADR-0018](../decisions/0018-electron-desktop-shell-and-supervision.md) |
| 2026-12-02 | [Console RCON Open/Close Churn & Local Zero-Login WebSocket `• POLLING`](2026-12-02-console-rcon-churn-and-local-ws-auth.md) | P0 | [ADR-0013](../decisions/0013-local-zero-login-and-exposure-gate.md) |
