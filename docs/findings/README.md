# Forensic Engineering Findings

This directory preserves verified forensic root-cause investigations from live runtime incidents as permanent engineering history. Each finding records the observed symptom, live runtime evidence, exact root-cause chain (`file:line`), surgical fix, verification gates, and linked Architecture Decision Record (ADR).

| Date | Incident | Severity | Linked ADR |
|---|---|---|---|
| 2026-12-02 | [Playit.gg Re-Enable `uvloop` `SIGABRT` Crash & Electron Recovery](2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md) | P0 | [ADR-0038](../decisions/0038-asyncio-loop-for-uvicorn-and-electron-backend-crash-recovery.md) |
| 2026-12-02 | [Console RCON Open/Close Churn & Local Zero-Login WebSocket `• POLLING`](2026-12-02-console-rcon-churn-and-local-ws-auth.md) | P0 | [ADR-0037](../decisions/0037-persistent-console-rcon-and-local-ws-auth-context.md) |
