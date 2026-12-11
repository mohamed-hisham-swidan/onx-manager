import { describe, it, expect, beforeEach } from "vitest";
import { renderHook } from "@testing-library/react";
import { useOperationStore } from "../stores/operationStore";
import type { OperationDetail } from "../types";
import {
  formatLifecycleLockLabel,
  getOperationKindLabel,
  useServerActiveOperation,
} from "./useServerActiveOperation";

function makeOp(overrides: Partial<OperationDetail>): OperationDetail {
  return {
    id: "op-1",
    type: "GENERIC",
    target_type: "server",
    target_id: "srv-1",
    actor_id: null,
    status: "RUNNING",
    idempotency_key: null,
    current_step_id: null,
    last_event_seq: 1,
    failure_code: null,
    error_message: null,
    cancellation_requested: false,
    timeout_seconds: 600,
    created_at: "2026-11-23T00:00:00Z",
    started_at: "2026-11-23T00:00:00Z",
    finished_at: null,
    elapsed_ms: 1000,
    steps: [],
    metadata: {},
    ...overrides,
  };
}

describe("useServerActiveOperation", () => {
  beforeEach(() => {
    useOperationStore.getState().reset();
  });

  it("does not lock edits for server power operations", () => {
    useOperationStore.setState({
      operations: { "op-start": makeOp({ id: "op-start", type: "START_SERVER" }) },
    });
    const { result } = renderHook(() => useServerActiveOperation("srv-1"));
    expect(result.current.isServerLocked).toBe(false);
    expect(result.current.activeOperation).toBeNull();
  });

  it("locks edits for merge and create branch operations", () => {
    useOperationStore.setState({
      operations: {
        "op-merge": makeOp({
          id: "op-merge",
          type: "MERGE_BRANCH",
          metadata: { kind: "merge_branch" },
        }),
      },
    });
    const { result } = renderHook(() => useServerActiveOperation("srv-1"));
    expect(result.current.isServerLocked).toBe(true);
    expect(result.current.lockLabel).toBe("Merging Branch…");
  });

  it("locks edits for live refresh kind carried on an upgrade operation", () => {
    useOperationStore.setState({
      operations: {
        "op-refresh": makeOp({
          id: "op-refresh",
          type: "SERVER_UPGRADE",
          metadata: { kind: "live_refresh" },
        }),
      },
    });
    const { result } = renderHook(() => useServerActiveOperation("srv-1"));
    expect(result.current.isServerLocked).toBe(true);
    expect(result.current.lockLabel).toBe("Applying Changes…");
  });

  it("ignores completed operations and operations for other servers", () => {
    useOperationStore.setState({
      operations: {
        "op-done": makeOp({ id: "op-done", type: "MERGE_BRANCH", status: "COMPLETED" }),
        "op-other": makeOp({ id: "op-other", type: "MERGE_BRANCH", target_id: "srv-2" }),
      },
    });
    const { result } = renderHook(() => useServerActiveOperation("srv-1"));
    expect(result.current.isServerLocked).toBe(false);
  });
});

describe("operation kind labels", () => {
  it("maps tracked kinds to human-readable labels", () => {
    expect(getOperationKindLabel({ kind: "live_refresh" })).toBe("Apply Changes");
    expect(getOperationKindLabel({ kind: "live_rollback" })).toBe("Undo Last Deploy");
    expect(getOperationKindLabel({ kind: "merge_branch" })).toBe("Merge Branch");
    expect(getOperationKindLabel({ kind: "create_branch" })).toBe("Create Branch");
    expect(getOperationKindLabel({ kind: "github_sync" })).toBe("GitHub Sync");
    expect(getOperationKindLabel({})).toBeNull();
    expect(getOperationKindLabel(null)).toBeNull();
  });

  it("formats lifecycle lock labels for power-adjacent and sync types", () => {
    expect(formatLifecycleLockLabel("MERGE_BRANCH")).toBe("Merging Branch…");
    expect(formatLifecycleLockLabel("CREATE_BRANCH")).toBe("Creating Branch…");
    expect(formatLifecycleLockLabel("GITHUB_SYNC")).toBe("Syncing GitHub…");
    expect(formatLifecycleLockLabel("CREATE_DATA_TEMPLATE")).toBe(
      "Creating Data Template…",
    );
  });
});
