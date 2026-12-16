import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useOperationStore } from "@/operations/stores/operationStore";
import { resetOperationPollersForTests } from "@/operations/hooks/useOperationPoller";
import { LiveSyncBanner } from "./LiveSyncBanner";

const mockRefreshServer = vi.fn();
const mockRestartServer = vi.fn();
const mockBranches = vi.fn();
const mockRefreshState = vi.fn();
const mockPreviewRefresh = vi.fn();
const mockApiRefreshServer = vi.fn();
const mockGetOperation = vi.fn();

vi.mock("@/server_manager/hooks/useVersioning", () => ({
  useVersioningBranches: () => ({ data: mockBranches() }),
  useVersioningRefreshState: () => ({ data: mockRefreshState() }),
  useVersioningMutations: () => ({
    refreshServer: { mutateAsync: mockRefreshServer, isPending: false },
  }),
}));

vi.mock("@/hooks/useAuthPermissions", () => ({
  useAuthPermissions: () => ({ canVersioning: () => true }),
}));

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    restartServer: mockRestartServer,
    previewVersioningRefresh: mockPreviewRefresh,
    refreshServer: mockApiRefreshServer,
    getOperation: mockGetOperation,
  }),
}));

const EMPTY_PREVIEW = {
  server_id: "srv-1",
  operation: "deploy",
  preview_id: "0".repeat(64),
  saved_sha: "newsha123456",
  deployed_sha: "oldsha123456",
  deployed_lock_sha256: null,
  live_sha256: "livehash123456",
  entries: [],
};

function twoFileConflictPreview() {
  return {
    ...EMPTY_PREVIEW,
    preview_id: "preview-two-files",
    entries: [
      {
        path: "config/server.properties",
        classification: "conflict",
        saved_change: "modify",
        live_change: "modify",
        action: "conflict",
      },
      {
        path: "plugins/Essentials/config.yml",
        classification: "conflict",
        saved_change: "modify",
        live_change: "modify",
        action: "conflict",
      },
    ],
  };
}

function operationDetail(overrides: Record<string, unknown>) {
  return {
    id: "op-live-sync-1",
    type: "SERVER_UPGRADE",
    target_type: "server",
    target_id: "srv-1",
    actor_id: null,
    status: "RUNNING",
    idempotency_key: null,
    current_step_id: "STAGE_FILES",
    last_event_seq: 1,
    failure_code: null,
    error_message: null,
    cancellation_requested: false,
    timeout_seconds: 600,
    created_at: "2026-12-12T17:35:56Z",
    started_at: "2026-12-12T17:35:56Z",
    finished_at: null,
    elapsed_ms: 1000,
    steps: [],
    metadata: { kind: "live_refresh" },
    ...overrides,
  };
}

function renderBanner(branch = "main", serverRunning = false) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ServerBranchContext.Provider
        value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch, setBranch: vi.fn(), gitBacked: true, serverMode: "advanced" }}
      >
        <LiveSyncBanner serverId="srv-1" serverRunning={serverRunning} />
      </ServerBranchContext.Provider>
    </QueryClientProvider>,
  );
}

describe("LiveSyncBanner", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetOperationPollersForTests();
    useOperationStore.getState().reset();
    mockPreviewRefresh.mockResolvedValue(EMPTY_PREVIEW);
    mockApiRefreshServer.mockResolvedValue({
      server_id: "srv-1",
      journal_id: "journal-1",
      phase: "queued",
      status: "RUNNING",
      operation_id: "op-live-sync-1",
      error: null,
    });
    mockGetOperation.mockResolvedValue(operationDetail({ status: "RUNNING", last_event_seq: 2 }));
    mockRestartServer.mockResolvedValue({});
    mockBranches.mockReturnValue([
      { id: "b-main", server_id: "srv-1", name: "main", head_commit_id: "newsha123456" },
    ]);
  });

  it("shows a subtle sync-on-Start note when stopped and main is pending", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "sync",
      latest_journal: null,
    });
    renderBanner();
    expect(screen.getByTestId("live-sync-banner")).toHaveTextContent(
      "Pending changes sync on Start",
    );
    expect(screen.queryByRole("button", { name: "Apply" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restart" })).not.toBeInTheDocument();
  });

  it("shows Restart directly when running and main is pending", async () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "sync",
      latest_journal: null,
    });
    renderBanner("main", true);
    expect(screen.getByTestId("live-sync-banner")).toHaveTextContent(
      "Pending changes on main",
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Restart" }));
    expect(mockRestartServer).toHaveBeenCalledWith("srv-1");
  });

  it("opens the conflict modal when Restart reports a live sync conflict", async () => {
    mockRestartServer.mockRejectedValueOnce(
      Object.assign(new Error("Live files conflict with main."), {
        code: "LIVE_SYNC_CONFLICT",
      }),
    );
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "sync",
      latest_journal: null,
    });
    renderBanner("main", true);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Restart" }));
    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Apply changes and restart server" }),
    ).toBeInTheDocument();
  });

  it("shows Resolve for conflict state and opens the conflict modal", async () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "conflict",
      latest_journal: null,
    });
    renderBanner("main", false);
    expect(screen.getByTestId("live-sync-banner")).toHaveTextContent(
      "Live file conflict with main",
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Resolve" }));
    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply changes" })).toBeInTheDocument();
  });

  it("shows diverged copy instead of pending when live diverged", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "diverged",
      latest_journal: null,
    });
    renderBanner();
    expect(screen.getByTestId("live-sync-banner")).toHaveTextContent("Live diverged from main");
    expect(screen.queryByRole("button", { name: "Restart" })).not.toBeInTheDocument();
  });

  it("stays hidden when main is already live", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "newsha123456",
      main_sync_state: "current",
      latest_journal: null,
    });
    renderBanner();
    expect(screen.queryByTestId("live-sync-banner")).not.toBeInTheDocument();
  });

  it("offers branch restart only for known unapplied commits on a running branch", async () => {
    const client = new QueryClient();
    const restart = vi.fn();
    const banner = (branch: string, activeCommit: string | null, running = true) => (
      <QueryClientProvider client={client}>
        <ServerBranchContext.Provider value={{
          selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(), branch,
          setBranch: vi.fn(), gitBacked: true, serverMode: "advanced",
        }}>
          <LiveSyncBanner serverId="srv-1" serverRunning={running} branchHead="new"
            activeCommit={activeCommit} onRestart={restart} />
        </ServerBranchContext.Provider>
      </QueryClientProvider>
    );
    const view = render(banner("dev", "old"));
    expect(screen.getByRole("status")).toHaveTextContent("Changes on dev");
    await userEvent.click(screen.getByRole("button", { name: "Restart" }));
    expect(restart).toHaveBeenCalledOnce();
    expect(mockRestartServer).not.toHaveBeenCalled();
    view.rerender(banner("dev", "new"));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    view.rerender(banner("other", null));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    view.rerender(banner("other", "old", false));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("does not show main sync state on non-main branches", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "sync",
      latest_journal: null,
    });
    renderBanner("feat-trial");
    expect(screen.queryByTestId("live-sync-banner")).not.toBeInTheDocument();
  });

  it("triggering resolution from a running server with two files keeps all live then switches one file to branch", async () => {
    mockPreviewRefresh.mockResolvedValue(twoFileConflictPreview());
    mockRestartServer.mockRejectedValueOnce(
      Object.assign(new Error("Live files conflict with main."), {
        code: "LIVE_SYNC_CONFLICT",
      }),
    );
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "sync",
      latest_journal: null,
    });
    renderBanner("main", true);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Restart" }));

    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Some live files differ from main. Choose which version to keep for each file.",
      ),
    ).toBeInTheDocument();
    expect(await screen.findByText("0 of 2 resolved")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply changes and restart server" })).toBeDisabled();

    // Hash identifiers stay in the closed technical disclosure, not the subtitle.
    const technicalDetails = screen.getByText("Saved Git SHA").closest("details");
    expect(technicalDetails).not.toBeNull();
    expect(technicalDetails).not.toHaveAttribute("open");

    await user.click(screen.getByRole("button", { name: "Keep all current server settings" }));
    expect(screen.getByText("2 of 2 resolved")).toBeInTheDocument();

    const propertiesGroup = screen.getByRole("group", { name: "config/server.properties" });
    const essentialsGroup = screen.getByRole("group", {
      name: "plugins/Essentials/config.yml",
    });
    expect(
      within(propertiesGroup).getByRole("button", { name: /Keep current server file/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(propertiesGroup).getByRole("button", { name: /Use main's file/ }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(
      within(essentialsGroup).getByRole("button", { name: /Keep current server file/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(essentialsGroup).getByRole("button", { name: /Use main's file/ }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "Apply changes and restart server" })).toBeEnabled();

    await user.click(
      within(propertiesGroup).getByRole("button", { name: /Use main's file/ }),
    );

    expect(
      within(propertiesGroup).getByRole("button", { name: /Use main's file/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(propertiesGroup).getByRole("button", { name: /Keep current server file/ }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(
      within(essentialsGroup).getByRole("button", { name: /Keep current server file/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      within(essentialsGroup).getByRole("button", { name: /Use main's file/ }),
    ).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("2 of 2 resolved")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply changes and restart server" })).toBeEnabled();
  });

  it("submits the chosen payload for a running server and shows the async failure reason from getOperation in the modal", async () => {
    mockPreviewRefresh.mockResolvedValue(twoFileConflictPreview());
    mockGetOperation.mockResolvedValue(
      operationDetail({
        status: "FAILED",
        last_event_seq: 3,
        failure_code: "INTERNAL_ERROR",
        error_message:
          "Lock order violation: lifecycle lease must be acquired before repo lease",
        finished_at: "2026-12-12T17:36:56Z",
      }),
    );
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "conflict",
      latest_journal: null,
    });
    renderBanner("main", true);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Resolve" }));
    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("0 of 2 resolved")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Keep all current server settings" }));
    await user.click(
      within(screen.getByRole("group", { name: "config/server.properties" })).getByRole(
        "button",
        { name: /Use main's file/ },
      ),
    );
    await user.click(screen.getByRole("button", { name: "Apply changes and restart server" }));

    expect(mockApiRefreshServer).toHaveBeenCalledTimes(1);
    expect(mockApiRefreshServer).toHaveBeenCalledWith("srv-1", {
      edit_selection: {
        preview_id: "preview-two-files",
        choices: {
          "config/server.properties": "saved",
          "plugins/Essentials/config.yml": "live",
        },
      },
      target_main_sha: "newsha123456",
      run_health_gate: false,
      background: true,
      start_after_apply: true,
    });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "The server lock was requested too late to sync files.",
    );
    expect(within(alert).getByRole("button", { name: "Reload preview" })).toBeInTheDocument();
    expect(mockGetOperation).toHaveBeenCalledWith("op-live-sync-1");
    expect(screen.getByRole("dialog", { name: "Resolve conflicts" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply changes and restart server" })).toBeEnabled();
  });

  it("stopped Apply changes submits start_after_apply false from a neutral accessible banner", async () => {
    mockPreviewRefresh.mockResolvedValue(twoFileConflictPreview());
    mockGetOperation.mockResolvedValue(
      operationDetail({
        status: "COMPLETED",
        last_event_seq: 4,
        current_step_id: null,
        finished_at: "2026-12-12T17:37:56Z",
      }),
    );
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "conflict",
      latest_journal: null,
    });
    renderBanner("main", false);

    const banner = screen.getByTestId("live-sync-banner");
    expect(banner).toHaveAttribute("role", "status");
    expect(banner).toHaveTextContent("Live file conflict with main");
    expect(banner).toHaveClass("notice-warning");
    expect(banner).not.toHaveClass("bg-status-warning-bg");
    expect(banner).not.toHaveClass("border-status-warning-border");
    expect(within(banner).getByRole("button", { name: "Resolve" })).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(within(banner).getByRole("button", { name: "Resolve" }));
    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("0 of 2 resolved")).toBeInTheDocument();

    const bootCheck = screen.getByLabelText(/Start the server and verify startup/);
    expect(bootCheck).not.toBeChecked();

    await user.click(screen.getByRole("button", { name: "Keep all current server settings" }));
    expect(screen.getByText("2 of 2 resolved")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Apply changes" }));

    expect(mockApiRefreshServer).toHaveBeenCalledTimes(1);
    expect(mockApiRefreshServer).toHaveBeenCalledWith("srv-1", {
      edit_selection: {
        preview_id: "preview-two-files",
        choices: {
          "config/server.properties": "live",
          "plugins/Essentials/config.yml": "live",
        },
      },
      target_main_sha: "newsha123456",
      run_health_gate: false,
      background: true,
      start_after_apply: false,
    });
    expect(mockGetOperation).toHaveBeenCalledWith("op-live-sync-1");
    await waitFor(() => {
      expect(
        screen.queryByRole("dialog", { name: "Resolve conflicts" }),
      ).not.toBeInTheDocument();
    });
  });
});
