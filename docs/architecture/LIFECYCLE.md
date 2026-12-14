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
| `RESTORING` | `"restoring"` | Immediate restore holds a mutation guard. An on-next-start restore stays pending until start/restart consumes it. |

Container liveness comes from Docker rather than a host PID. While the backend is running, its supervisor checks the container and uses startup logs and crash reports to determine readiness; a delayed boot can also be verified with a Server List Ping. A running container can therefore remain `STARTING`. On backend restart, reconciliation checks Docker state and can reattach supervision to a live container.

Persisted status, Docker liveness and readiness are separate facts. An unavailable daemon does not prove absence. Startup recovery replays durable swap journals or fences the affected server as `RECOVERY_REQUIRED` rather than discarding an ambiguous tree. See [ADR-0021](../decisions/0021-transactional-recovery-and-fail-closed-liveness.md).

### Continuous exit detection

Startup reconciliation reattaches `RuntimeSupervisor` in running-watch mode for verified, already-running main containers. `MetricsCollector` also requests a Docker liveness check when an expected container disappears from a successful stats sweep. Missing statistics, a failed Docker call or log EOF alone do not prove a crash.

For `main`, an active lifecycle lease suppresses the competing exit check during **Stop** or **Restart**. A confirmed unexpected exit transitions the server to crashed and emits `ServerCrashedEvent`. Non-main reconciliation checks the individual container, accounts for an intentional stop, records the branch outcome and publishes `BranchRuntimeStoppedEvent` without marking `main` crashed. The Docker log producer exits on confirmed termination instead of repeatedly attaching with `--tail`.

### Non-main branch restarts

While the branch runs, ordinary configuration and add-on edits go to its worktree. A pending-restart notice distinguishes saved changes from the deployed revision. On a normal restart the stopped runtime refreshes tracked files and add-ons from the latest committed revision, retaining the branch’s world and other mutable Class-C data. Commit changes first; a dirty worktree is not the running revision. Destroying the runtime or replacing its data template is different from a normal restart.

Stop the branch before deleting or archiving it, changing its version or installing a modpack. See [exposure on stop, crash and resume](../DEPLOYMENT.md#panel-and-game-exposure).

Ordinary panel shutdown leaves games running. Owner-only **Safe Drain / Stop All** previews main runtimes and rechecks confirmed identities before stopping them. An unknown or failed result is unresolved. See [ADR-0023](../decisions/0023-https-ingress-private-api-and-async-operations.md).

Confirm the discovered world inventory before import or protected capture; add supported custom roots for plugin-managed worlds instead of assuming the default `world` directory. A missing required root is not a new world to initialize. Review explicit backup/template delete-or-archive choices when deleting a server. Investigate unknown liveness, ambiguous ownership and pinned recovery data before orphan cleanup.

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
