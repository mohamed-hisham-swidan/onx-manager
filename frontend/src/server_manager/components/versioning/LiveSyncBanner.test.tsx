import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { LiveSyncBanner } from "./LiveSyncBanner";

const mockRefreshServer = vi.fn();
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
    mockBranches.mockReturnValue([
      { id: "b-main", server_id: "srv-1", name: "main", head_commit_id: "newsha123456" },
    ]);
  });

  it("shows a clear apply prompt when main has merged commits not yet live", async () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      latest_journal: null,
    });
    renderBanner();
    expect(screen.getByTestId("live-sync-banner")).toHaveTextContent(
      "Unapplied changes on main",
    );

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(
      await screen.findByRole("dialog", { name: "Deploy main to Live Server" }),
    ).toBeInTheDocument();
  });

  it("stays hidden when main is already live", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "newsha123456",
      latest_journal: null,
    });
    renderBanner();
    expect(screen.queryByTestId("live-sync-banner")).not.toBeInTheDocument();
  });

  it("passes serverRunning=true to the deploy modal while the server runs", async () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      latest_journal: null,
    });
    renderBanner("main", true);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Apply" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Deploy main to Live Server",
    });
    const restart = screen.getByLabelText("Restart");
    expect(restart).toBeInTheDocument();
    expect(restart).toBeChecked();
    expect(dialog).toBeInTheDocument();
  });

  it("stays hidden on non-main branches", () => {
    mockRefreshState.mockReturnValue({
      server_id: "srv-1",
      live_commit_sha: "oldsha123456",
      latest_journal: null,
    });
    renderBanner("feat-trial");
    expect(screen.queryByTestId("live-sync-banner")).not.toBeInTheDocument();
  });
});
