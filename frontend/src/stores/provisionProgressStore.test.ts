import { describe, it, expect, beforeEach, vi, afterEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import {
  useProvisionProgressStore,
  toProvisionProgressEvent,
} from "./provisionProgressStore";
import { useProvisionProgress } from "@/server_manager/hooks/useProvisionProgress";
import type { ProvisioningSnapshot } from "@/server_manager/types";

const getServerMock = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    getServer: getServerMock,
  }),
}));

vi.mock("@/hooks/useWebSocket", () => ({
  subscribeChannels: vi.fn(),
  unsubscribeChannels: vi.fn(),
}));

function makeSnapshot(overrides: Partial<ProvisioningSnapshot> = {}): ProvisioningSnapshot {
  return {
    server_id: "srv-forge",
    server_name: "Forge Realm",
    server_type: "forge",
    minecraft_version: "1.20.1",
    mode: "simple",
    status: "running",
    revision: 1,
    attempt: 1,
    run_id: "run-1",
    started_at: "2026-12-06T12:00:00Z",
    finished_at: null,
    elapsed_ms: 1000,
    current_step_id: "verify_and_install",
    percent: 60,
    message: "Running loader installer...",
    error: null,
    failed_step_id: null,
    steps: [
      { id: "prepare_workspace", label: "Prepare Workspace", status: "completed", elapsed_ms: 100 },
      { id: "download_core", label: "Download Server Core", status: "completed", elapsed_ms: 500 },
      { id: "verify_and_install", label: "Verify & Install", status: "running", elapsed_ms: 400 },
      { id: "prepare_runtime", label: "Prepare Runtime", status: "pending", elapsed_ms: 0 },
      { id: "finalize", label: "Finalize", status: "pending", elapsed_ms: 0 },
    ],
    active_transfer: null,
    activity: [],
    artifacts: [],
    ...overrides,
  };
}

describe("provisionProgressStore monotonic ordering & stage sanitization", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useProvisionProgressStore.getState().clear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("ignores stale HTTP GET snapshot arriving after a newer WS revision", () => {
    const newerWs = makeSnapshot({
      revision: 7,
      attempt: 1,
      percent: 78,
      message: "Installing minecraft...",
    });
    const staleGet = makeSnapshot({
      revision: 3,
      attempt: 1,
      percent: 30,
      current_step_id: "download_core",
      message: "Downloading forge-installer.jar...",
    });

    useProvisionProgressStore.getState().setProgress("srv-forge", {
      stage: "installing_minecraft",
      percent: 78,
      message: "Installing minecraft...",
      timestamp: Date.now(),
      snapshot: newerWs,
    });

    useProvisionProgressStore.getState().setSnapshot("srv-forge", staleGet);

    const current = useProvisionProgressStore.getState().getProgress("srv-forge");
    expect(current?.snapshot?.revision).toBe(7);
    expect(current?.message).toBe("Installing minecraft...");
  });

  it("allows a newer retry attempt to supersede an earlier terminal failed snapshot", () => {
    const failedAttempt1 = makeSnapshot({
      status: "failed",
      attempt: 1,
      revision: 12,
      error: "Installer exited with code 1",
      message: "Installer exited with code 1",
    });
    const runningAttempt2 = makeSnapshot({
      status: "running",
      attempt: 2,
      revision: 13,
      run_id: "run-2",
      current_step_id: "download_core",
      percent: 20,
      message: "Retrying installer...",
    });

    useProvisionProgressStore.getState().setSnapshot("srv-forge", failedAttempt1);
    expect(useProvisionProgressStore.getState().getProgress("srv-forge")?.stage).toBe("failed");

    useProvisionProgressStore.getState().setSnapshot("srv-forge", runningAttempt2);
    const updated = useProvisionProgressStore.getState().getProgress("srv-forge");
    expect(updated?.snapshot?.status).toBe("running");
    expect(updated?.snapshot?.attempt).toBe(2);
    expect(updated?.stage).toBe("download_core");
  });

  it("never lets a raw WS failed/success stage override a running snapshot", () => {
    const runningSnap = makeSnapshot({ status: "running", revision: 5 });
    const parsedFailed = toProvisionProgressEvent({
      event_type: "ForgeProvisionProgressEvent",
      server_id: "srv-forge",
      stage: "failed",
      percent: 60,
      message: "Cant Find Class: com/mojang/brigadier/exceptions/Dynamic4CommandExceptionType$Function",
      snapshot: runningSnap,
    });
    expect(parsedFailed).not.toBeNull();
    expect(parsedFailed?.stage).toBe("verify_and_install");

    useProvisionProgressStore.getState().setProgress("srv-forge", parsedFailed!);
    expect(useProvisionProgressStore.getState().getProgress("srv-forge")?.stage).toBe(
      "verify_and_install",
    );

    // Snapshot-less raw failed event also cannot flip stage to failed while running snapshot exists
    useProvisionProgressStore.getState().setProgress("srv-forge", {
      stage: "failed",
      percent: null,
      message: "Error text",
      timestamp: Date.now(),
    });
    expect(useProvisionProgressStore.getState().getProgress("srv-forge")?.stage).toBe(
      "verify_and_install",
    );
  });

  it("enforces single-flight HTTP polling in useProvisionProgress", async () => {
    vi.useFakeTimers();
    let resolveFirst: ((val: unknown) => void) | null = null;
    getServerMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    );

    useProvisionProgressStore.getState().setSnapshot("srv-forge", makeSnapshot({ revision: 2 }));

    const { unmount } = renderHook(() =>
      useProvisionProgress("srv-forge", {
        enablePollingFallback: true,
        pollIntervalMs: 1500,
      }),
    );

    expect(getServerMock).toHaveBeenCalledTimes(1);

    // Advance past two intervals while first request is still in-flight
    await act(async () => {
      vi.advanceTimersByTime(3500);
    });
    expect(getServerMock).toHaveBeenCalledTimes(1);

    // Resolve first request, then next interval should fire
    await act(async () => {
      resolveFirst?.({ provisioning_progress: makeSnapshot({ revision: 3 }) });
      await Promise.resolve();
    });
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    expect(getServerMock).toHaveBeenCalledTimes(2);
    unmount();
  });
});
