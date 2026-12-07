# Server Lifecycle State Machine

**Aggregate Root:** `Server` (`backend/app/modules/server/domain/aggregate.py`)  
**Total States:** 10 `ServerStatus` states

---

## 1. State Definitions

| State | Enum Value | Description |
|---|---|---|
| `CREATED` | `"created"` | Server record created in database; files provisioned on disk, ready to start. |
| `PROVISIONING` | `"provisioning"` | Background provisioning is underway, including runnable JAR preparation or Forge/NeoForge installation. |
| `PROVISIONING_FAILED` | `"provisioning_failed"` | Background provisioning failed without invalidating the server record; retryability is recorded separately. |
| `BROKEN` | `"broken"` | Installation or integrity validation failed fatally; the server requires repair or reinstall. |
| `STARTING` | `"starting"` | The Docker container has been launched; startup readiness is still being checked. |
| `RUNNING` | `"running"` | The Minecraft server has passed startup readiness or was recovered as running by reconciliation. |
| `STOPPING` | `"stopping"` | A stop is in progress; the panel is waiting for the container to exit. |
| `STOPPED` | `"stopped"` | The panel recorded a clean stop or reconciled the runtime as stopped; this is not independent proof of runtime absence. |
| `CRASHED` | `"crashed"` | The panel detected an abnormal container exit or provider failure and recorded diagnostics when available. |
| `RESTORING` | `"restoring"` | The immediate restore command persists this guard before file work so ordinary concurrent starts are rejected. Its `finally` path attempts to return the server to `STOPPED`, even after a reported restore failure. The state alone proves neither settlement nor recoverability. |

Container liveness comes from Docker rather than a host PID. While the backend is running, its supervisor checks the container and uses startup logs and crash reports to determine readiness; a delayed boot can also be verified with a Server List Ping. A running container can therefore remain `STARTING`. On backend restart, reconciliation checks Docker state and can reattach supervision to a live container.

Persisted state, container liveness and Minecraft readiness are separate facts. Current recovery does not prove runtime absence across every error path or replay every interrupted filesystem transaction. A backend crash can strand `RESTORING`; the two-tier path stages and journals directory swaps, but startup does not discover every restore journal and a failed take-back is not proof that the previous live tree survived. An on-next-start restore stays pending until start/restart consumes it, not in `RESTORING` merely because it was accepted.

**Accepted, pending:** [ADR-0021](../decisions/0021-transactional-recovery-and-fail-closed-liveness.md) requires durable fenced intent, verified preimages, replay or per-server fencing, and positive absence rather than assumed stopped. [ADR-0023](../decisions/0023-https-ingress-private-api-and-async-operations.md) defines deferred durable operation leases, reattachment, Safe Drain and authoritative REST outcomes. Current asynchronous tracking does not resume all interrupted operations; see [Database](DATABASE.md#operations-subsystem).

See [Providers](PROVIDERS.md) for Docker status and RCON behavior and [Provisioning](PROVISIONING.md) for installer behavior.

---

## 2. State Transition Diagram

This diagram shows permitted aggregate transitions. A permitted edge does not imply that every API command can trigger it.

```mermaid
stateDiagram-v2
    [*] --> CREATED : create
    CREATED --> STARTING : Start
    CREATED --> PROVISIONING : Auto-install
    CREATED --> BROKEN : Validation failure
    CREATED --> RESTORING : Restore
    PROVISIONING --> CREATED : Install complete or cancel
    PROVISIONING --> STARTING : Begin start
    PROVISIONING --> BROKEN : Install failure
    PROVISIONING --> PROVISIONING_FAILED : Fail
    PROVISIONING_FAILED --> PROVISIONING : Retry
    PROVISIONING_FAILED --> CREATED : Reset
    PROVISIONING_FAILED --> BROKEN : Unrecoverable
    BROKEN --> STARTING : Repair and start
    BROKEN --> CREATED : Reset
    BROKEN --> PROVISIONING : Reinstall
    STARTING --> RUNNING : Ready
    STARTING --> CRASHED : Abnormal container exit or provider failure
    STARTING --> STOPPING : Stop
    STARTING --> STOPPED : Exit
    RUNNING --> STOPPING : Stop
    RUNNING --> CRASHED : Abnormal container exit or provider failure
    RUNNING --> STOPPED : Exit
    STOPPING --> STOPPED : Exit
    STOPPING --> CRASHED : Failure
    STOPPING --> RUNNING : Stop cancelled
    STOPPED --> STARTING : Start
    STOPPED --> RUNNING : Reconcile
    STOPPED --> RESTORING : Restore
    CRASHED --> STARTING : Auto-recovery
    CRASHED --> RUNNING : Reconcile
    CRASHED --> STOPPED : Acknowledge
    CRASHED --> RESTORING : Restore
    RESTORING --> STOPPED : Reset restore guard
    RESTORING --> BROKEN : Allowed failure transition
```

---

## 3. Valid Transitions Matrix (`_SERVER_TRANSITIONS`)

```python
_SERVER_TRANSITIONS = {
    ServerStatus.CREATED: {
        ServerStatus.STARTING,
        ServerStatus.BROKEN,
        ServerStatus.PROVISIONING,
        ServerStatus.RESTORING,
    },
    ServerStatus.PROVISIONING: {
        ServerStatus.CREATED,
        ServerStatus.STARTING,
        ServerStatus.BROKEN,
        ServerStatus.PROVISIONING_FAILED,
    },
    ServerStatus.PROVISIONING_FAILED: {
        ServerStatus.PROVISIONING,
        ServerStatus.CREATED,
        ServerStatus.BROKEN,
    },
    ServerStatus.BROKEN: {
        ServerStatus.STARTING,
        ServerStatus.CREATED,
        ServerStatus.PROVISIONING,
    },
    ServerStatus.STARTING: {
        ServerStatus.RUNNING,
        ServerStatus.CRASHED,
        ServerStatus.STOPPING,
        ServerStatus.STOPPED,
    },
    ServerStatus.RUNNING: {
        ServerStatus.STOPPING,
        ServerStatus.CRASHED,
        ServerStatus.STOPPED,
    },
    ServerStatus.STOPPING: {
        ServerStatus.STOPPED,
        ServerStatus.CRASHED,
        ServerStatus.RUNNING,
    },
    ServerStatus.STOPPED: {
        ServerStatus.STARTING,
        ServerStatus.RUNNING,
        ServerStatus.RESTORING,
    },
    ServerStatus.CRASHED: {
        ServerStatus.STARTING,
        ServerStatus.RUNNING,
        ServerStatus.STOPPED,
        ServerStatus.RESTORING,
    },
    ServerStatus.RESTORING: {
        ServerStatus.STOPPED,
        ServerStatus.BROKEN,
    },
}
```
