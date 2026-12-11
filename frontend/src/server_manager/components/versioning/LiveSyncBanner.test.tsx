import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { LiveSyncBanner } from "./LiveSyncBanner";

const mockRefreshServer = vi.fn();
const mockRestartServer = vi.fn();
const mockBranches = vi.fn();
const mockRefreshState = vi.fn();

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
    previewVersioningRefresh: () =>
      Promise.resolve({
        server_id: "srv-1",
        operation: "deploy",
        preview_id: "0".repeat(64),
        saved_sha: "newsha123456",
        deployed_sha: "oldsha123456",
        entries: [],
      }),
  }),
}));

function renderBanner(branch = "main", serverRunning = false) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ServerBranchContext.Provider
        value={{ branch, setBranch: vi.fn(), gitBacked: true, serverMode: "advanced" }}
      >
        <LiveSyncBanner serverId="srv-1" serverRunning={serverRunning} />
      </ServerBranchContext.Provider>
    </QueryClientProvider>,
  );
}

describe("LiveSyncBanner", () => {
  beforeEach(() => {
    vi.clearAllMocks();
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
      screen.getByRole("button", { name: "Resolve & Restart" }),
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
    expect(screen.getByRole("button", { name: "Resolve & Start" })).toBeInTheDocument();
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

  it("stays hidden on non-main branches", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      main_sync_state: "sync",
      latest_journal: null,
    });
    renderBanner("feat-trial");
    expect(screen.queryByTestId("live-sync-banner")).not.toBeInTheDocument();
  });
});
