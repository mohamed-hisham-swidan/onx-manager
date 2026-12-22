import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { OperationDetailsModal } from "./OperationDetailsModal";
import { useOperationStore } from "../stores/operationStore";
import { queryClient } from "@/services/queryClient";
import type { OperationDetail } from "../types";

const mockApi = vi.hoisted(() => ({
  getOperation: vi.fn(),
  cancelOperation: vi.fn(),
  installModpack: vi.fn(),
  getSetupStatus: vi.fn(),
}));

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => mockApi,
}));

describe("OperationDetailsModal", () => {
  const mockOp: OperationDetail = {
    id: "op-1",
    type: "BACKUP_RESTORE",
    target_type: "server",
    target_id: "srv-alpha",
    actor_id: "usr-1",
    status: "RUNNING",
    idempotency_key: "idem-1",
    current_step_id: "ADMISSION_CHECK",
    last_event_seq: 1,
    failure_code: null,
    error_message: null,
    cancellation_requested: false,
    timeout_seconds: 600,
    created_at: "2026-09-27T12:00:00Z",
    started_at: "2026-09-27T12:00:01Z",
    finished_at: null,
    elapsed_ms: 4500,
    steps: [
      {
        id: "step-1",
        step_id: "ADMISSION_CHECK",
        sequence: 1,
        status: "IN_PROGRESS",
        progress: 0.5,
        elapsed_ms: 4500,
        message_key: null,
        safe_to_retry: true,
        context: {},
        started_at: "2026-09-27T12:00:01Z",
        completed_at: null,
      },
    ],
    metadata: {},
  };

  beforeEach(() => {
    vi.clearAllMocks();
    useOperationStore.getState().reset();
    mockApi.getOperation.mockResolvedValue(mockOp);
    mockApi.cancelOperation.mockResolvedValue({ ...mockOp, status: "CANCEL_REQUESTED" });
    mockApi.getSetupStatus.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: true,
    });
    useOperationStore.setState({
      operations: { [mockOp.id]: mockOp },
      activeDetailsId: mockOp.id,
      logs: {
        [mockOp.id]: [{ level: "info", line: "Unpacking archive...", timestamp: 1727438400 }],
      },
      gapDetectedOperations: {},
      loadErrors: {},
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders a centered details modal with title, status badge, and target", () => {
    render(<OperationDetailsModal operationId="op-1" />);

    expect(screen.getByTestId("operation-details-modal")).toBeInTheDocument();
    expect(screen.queryByTestId("operation-drawer")).not.toBeInTheDocument();
    const dialog = screen.getByRole("dialog");
    expect(dialog.className).not.toContain("lg:right-4");
    expect(dialog.className).not.toContain("w-[460px]");
    expect(screen.getByText("Restore Backup")).toBeInTheDocument();
    expect(screen.queryByText("BACKUP_RESTORE")).not.toBeInTheDocument();
    expect(screen.getByTestId("operation-status-badge")).toHaveTextContent("RUNNING");
    expect(screen.getByText("server:srv-alpha")).toBeInTheDocument();
    expect(screen.getByText("Admission Check")).toBeInTheDocument();
    expect(screen.getByText("Unpacking archive...")).toBeInTheDocument();
  });

  it("renders a human-readable title for a failed PREPARE_UPGRADE_TEST operation", () => {
    const failed: OperationDetail = {
      ...mockOp,
      id: "op-prepare",
      type: "PREPARE_UPGRADE_TEST",
      status: "FAILED",
      failure_code: "BRANCH_CONCURRENCY_LIMIT",
      error_message: "Branch 'test' is already running",
    };
    useOperationStore.setState({ operations: { [failed.id]: failed } });
    render(<OperationDetailsModal operationId={failed.id} />);
    expect(screen.getByText("Prepare Upgrade Test")).toBeInTheDocument();
    expect(screen.queryByText("PREPARE_UPGRADE_TEST")).not.toBeInTheDocument();
    expect(screen.getByTestId("operation-status-badge")).toHaveTextContent("FAILED");
  });

  it("links a failed sync to review instead of repeating a stale selection", () => {
    const failed = { ...mockOp, status: "FAILED" as const, failure_code: "LIVE_SYNC_CONFLICT", current_step_id: "STAGE_FILES" };
    useOperationStore.setState({ operations: { [failed.id]: failed } });
    render(<OperationDetailsModal operationId={failed.id} onRetry={vi.fn()} />);
    expect(screen.getByRole("link", { name: "Resolve Conflicts" })).toHaveAttribute(
      "href", "/servers/srv-alpha/versioning?resolve=true",
    );
    expect(screen.queryByRole("button", { name: "Retry Operation" })).not.toBeInTheDocument();
    expect(screen.getByTestId("failure-code-badge")).toHaveTextContent("LIVE_SYNC_CONFLICT");
    expect(screen.getByText(/Step: STAGE_FILES/).closest("details")).not.toHaveAttribute("open");
    fireEvent.click(screen.getByText("Technical details"));
    expect(screen.getByText(/Step: STAGE_FILES/)).toBeVisible();
  });

  it.each([false, true])("reports a failed load and retries by GET with cached state=%s", async (known) => {
    if (!known) useOperationStore.getState().reset();
    mockApi.getOperation.mockRejectedValue(new Error("Offline"));
    render(<OperationDetailsModal operationId={mockOp.id} />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      known ? /showing last known operation state/i : /could not load operation state/i,
    );
    expect(screen.getByTestId("operation-status-badge")).toHaveTextContent(
      known ? "RUNNING" : "UNAVAILABLE",
    );
    mockApi.getOperation.mockResolvedValueOnce({ ...mockOp, last_event_seq: 2, status: "COMPLETED" });
    fireEvent.click(screen.getByRole("button", { name: "Retry loading status" }));
    await waitFor(() => expect(screen.getByTestId("operation-status-badge")).toHaveTextContent("COMPLETED"));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(mockApi.getOperation).toHaveBeenLastCalledWith(mockOp.id);
    expect(mockApi.cancelOperation).not.toHaveBeenCalled();
  });

  it("invokes onCancel when Cancel Operation button is clicked", async () => {
    const handleCancel = vi.fn().mockResolvedValue(undefined);
    render(<OperationDetailsModal operationId="op-1" onCancel={handleCancel} />);

    const cancelBtn = screen.getByTestId("operation-cancel-button");
    expect(screen.queryByRole("button", { name: "Dismiss operation" })).not.toBeInTheDocument();
    expect(cancelBtn).toBeInTheDocument();
    fireEvent.click(cancelBtn);
    expect(handleCancel).toHaveBeenCalledWith("op-1");
  });

  it("retries the same staged pack with its saved options and supersedes the failed attempt", async () => {
    const failed: OperationDetail = {
      ...mockOp, type: "MODPACK_INSTALL", status: "FAILED",
      metadata: {
        staged_pack_id: "pack-1",
        install_request: { staged_pack_id: "pack-1", branch: "modpack", excluded_paths: ["mods/a.jar"] },
      },
    };
    useOperationStore.getState().setOperation(failed);
    mockApi.installModpack.mockResolvedValue({ operation_id: "replacement" });
    render(<OperationDetailsModal operationId={failed.id} onRetry={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Retry Operation" }));
    await waitFor(() => expect(useOperationStore.getState().activeDetailsId).toBe("replacement"));
    expect(mockApi.installModpack).toHaveBeenCalledWith("srv-alpha", {
      staged_pack_id: "pack-1", branch: "modpack", excluded_paths: ["mods/a.jar"], async_mode: true,
    });
    expect(useOperationStore.getState().dismissedOperations.has(failed.id)).toBe(true);
  });

  it("invokes onClose and closes the modal on close button click", () => {
    const handleClose = vi.fn();
    render(<OperationDetailsModal operationId="op-1" onClose={handleClose} />);

    const closeBtn = screen.getByRole("button", { name: "Close operation details" });
    fireEvent.click(closeBtn);
    expect(handleClose).toHaveBeenCalledTimes(1);
    expect(useOperationStore.getState().activeDetailsId).toBeNull();
  });

  it("polls GET /operations/{id} every 1.5s while RUNNING, hydrates logs, and invalidates caches on completion", async () => {
    vi.useFakeTimers();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const runningOp: OperationDetail = {
      ...mockOp,
      id: "op-poll-1",
      type: "SERVER_UPGRADE",
      status: "RUNNING",
      current_step_id: "PREPARE_AND_DOWNLOAD",
      steps: [
        {
          id: "st-1",
          step_id: "PREPARE_AND_DOWNLOAD",
          sequence: 1,
          status: "IN_PROGRESS",
          progress: null,
          elapsed_ms: 0,
          message_key: "Preparing",
          safe_to_retry: false,
          context: {},
          started_at: new Date(Date.now() - 5000).toISOString(),
          completed_at: null,
        },
      ],
      metadata: {
        logs: [
          { level: "info", line: "Downloading Purpur 1.21.11...", timestamp: 1727438401 },
        ],
      },
    };
    const completedOp: OperationDetail = {
      ...runningOp,
      status: "COMPLETED",
      finished_at: new Date().toISOString(),
      steps: [{ ...runningOp.steps[0], status: "COMPLETED", elapsed_ms: 6500 }],
      metadata: {
        logs: [
          { level: "info", line: "Downloading Purpur 1.21.11...", timestamp: 1727438401 },
          { level: "info", line: "Upgrade verified and active.", timestamp: 1727438407 },
        ],
      },
    };
    mockApi.getOperation
      .mockResolvedValueOnce(runningOp)
      .mockResolvedValueOnce(completedOp);

    useOperationStore.setState({
      operations: {},
      activeDetailsId: "op-poll-1",
      logs: {},
      gapDetectedOperations: {},
    });

    render(<OperationDetailsModal operationId="op-poll-1" />);

    await act(async () => {
      await Promise.resolve();
    });
    expect(mockApi.getOperation).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Downloading Purpur 1.21.11...")).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(mockApi.getOperation).toHaveBeenCalledTimes(2);
    expect(screen.getByText("Upgrade verified and active.")).toBeInTheDocument();
    expect(screen.getByTestId("operation-status-badge")).toHaveTextContent("COMPLETED");
    expect(invalidateSpy).toHaveBeenCalled();
    const invalidatedKeys = invalidateSpy.mock.calls.map((c) => JSON.stringify(c[0]?.queryKey));
    expect(invalidatedKeys).toContain(JSON.stringify(["plugins", "list", "srv-alpha"]));
    expect(invalidatedKeys).toContain(JSON.stringify(["versioning", "branch-runtime", "srv-alpha"]));
    invalidateSpy.mockRestore();
  });

  it("falls back to api.cancelOperation when onCancel prop is omitted", async () => {
    render(<OperationDetailsModal operationId="op-1" />);
    const cancelBtn = screen.getByTestId("operation-cancel-button");
    fireEvent.click(cancelBtn);
    await waitFor(() => {
      expect(mockApi.cancelOperation).toHaveBeenCalledWith("op-1");
    });
  });

  it("traps and restores focus and respects Escape in the centered modal", async () => {
    const opener = document.createElement("button");
    opener.textContent = "Open Operations";
    document.body.appendChild(opener);
    opener.focus();

    const onClose = vi.fn();
    const { unmount } = render(<OperationDetailsModal operationId="op-1" onClose={onClose} />);

    await waitFor(() => {
      const dialog = screen.getByRole("dialog");
      expect(dialog).toHaveAttribute("aria-modal", "true");
      expect(dialog.contains(document.activeElement)).toBe(true);
    });
    expect(document.body.style.overflow).toBe("hidden");

    const closeBtn = screen.getByRole("button", { name: "Close operation details" });
    const cancelBtn = screen.getByTestId("operation-cancel-button");
    cancelBtn.focus();
    fireEvent.keyDown(window, { key: "Tab", shiftKey: false });
    expect(document.activeElement).toBe(closeBtn);

    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);

    unmount();
    expect(document.activeElement).toBe(opener);
    expect(document.body.style.overflow).toBe("");

    document.body.removeChild(opener);
  });

  it("disables Retry with WindowsDeferredHint for failed MODPACK_INSTALL on Windows", async () => {
    mockApi.getSetupStatus.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: false,
    });

    const failedModpack: OperationDetail = {
      ...mockOp,
      id: "op-modpack-win",
      type: "MODPACK_INSTALL",
      status: "FAILED",
      error_message: "Modpack installation failed",
      metadata: { staged_pack_id: "pack-1" },
    };
    const onRetry = vi.fn().mockResolvedValue(undefined);
    useOperationStore.getState().setOperation(failedModpack);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { unmount } = render(
      <QueryClientProvider client={qc}>
        <OperationDetailsModal operationId={failedModpack.id} onRetry={onRetry} />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("operation-retry-button")).toBeDisabled();
    });
    expect(screen.getByTestId("operation-retry-windows-hint")).toHaveTextContent("v0.1.2");
    fireEvent.click(screen.getByTestId("operation-retry-button"));
    expect(onRetry).not.toHaveBeenCalled();
    expect(mockApi.installModpack).not.toHaveBeenCalled();
    unmount();

    // Non-modpack operations remain retryable on native Windows
    const failedBackup: OperationDetail = {
      ...mockOp,
      id: "op-backup-win",
      type: "BACKUP_RESTORE",
      status: "FAILED",
      error_message: "Restore failed",
    };
    useOperationStore.getState().setOperation(failedBackup);
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc2}>
        <OperationDetailsModal operationId={failedBackup.id} onRetry={onRetry} />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("operation-retry-button")).toBeEnabled();
    });
    expect(screen.queryByTestId("operation-retry-windows-hint")).not.toBeInTheDocument();
  });
});
