# Server Lifecycle State Machine

**Status:** Living Reference (Synchronized with live codebase)  
**Aggregate Root:** `Server` (`backend/app/modules/server/domain/aggregate.py`)  
**Total States:** 10 `ServerStatus` states

---

## 1. State Definitions

| State | Enum Value | Description |
|---|---|---|
| `CREATED` | `"created"` | Server record created in database; files provisioned on disk, ready to start. |
| `PROVISIONING` | `"provisioning"` | Asynchronous Forge/NeoForge auto-installer running in background. |
| `PROVISIONING_FAILED` | `"provisioning_failed"` | Auto-installation encountered error (transient network failure, corrupt download, or bad installer). |
| `BROKEN` | `"broken"` | Installation or integrity validation failed; the server requires repair or reinstall. |
| `STARTING` | `"starting"` | Launch command executed; supervisor waiting for port bind and "Done (" console confirmation. |
| `RUNNING` | `"running"` | Process active, port bound, heartbeat verified by `RuntimeSupervisor`. |
| `STOPPING` | `"stopping"` | Graceful `/stop` command issued; waiting for process exit within timeout. |
| `STOPPED` | `"stopped"` | Process terminated cleanly; all OS resources released. |
| `CRASHED` | `"crashed"` | Process died unexpectedly, PID lost, or heartbeat verification failed. |
| `RESTORING` | `"restoring"` | Backup restore in progress; resolves to `STOPPED` on success or `BROKEN` on failure. |

---

## 2. State Transition Diagram

```mermaid
stateDiagram-v2
    [*] --> CREATED : create
    CREATED --> STARTING : Start
    CREATED --> PROVISIONING : Auto-install
    CREATED --> BROKEN : Validation failure
    CREATED --> RESTORING : Restore
    PROVISIONING --> CREATED : Cancel
    PROVISIONING --> STARTING : Install complete
    PROVISIONING --> BROKEN : Install failure
    PROVISIONING --> PROVISIONING_FAILED : Fail
    PROVISIONING_FAILED --> PROVISIONING : Retry
    PROVISIONING_FAILED --> CREATED : Reset
    PROVISIONING_FAILED --> BROKEN : Unrecoverable
    BROKEN --> STARTING : Repair and start
    BROKEN --> CREATED : Reset
    BROKEN --> PROVISIONING : Reinstall
    STARTING --> RUNNING : Ready
    STARTING --> CRASHED : Process loss
    STARTING --> STOPPING : Stop
    STARTING --> STOPPED : Exit
    RUNNING --> STOPPING : Stop
    RUNNING --> CRASHED : Unexpected death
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
    RESTORING --> STOPPED : Restore complete
    RESTORING --> BROKEN : Restore failed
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
