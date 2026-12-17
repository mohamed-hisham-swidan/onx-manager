import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerShell } from "./ServerShell";
import { useServerDetail, useServersList } from "@/server_manager/hooks/useServers";

const getServerBranchesMock = vi.fn();
const getRefreshStateMock = vi.fn();
const scanLiveChangesMock = vi.fn();
const createServerBranchMock = vi.fn();
const createServerCommitMock = vi.fn();
const mockRestartMutate = vi.fn();
const mockStartMutate = vi.fn();
const mockPreviewRefresh = vi.fn();
const mockRefreshServer = vi.fn();

vi.mock("@/services/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api")>();
  return {
    ...actual,
    createAuthenticatedApi: () => ({
      getServerBranches: getServerBranchesMock,
      getRefreshState: getRefreshStateMock,
      scanLiveChanges: scanLiveChangesMock,
      createServerBranch: createServerBranchMock,
      createServerCommit: createServerCommitMock,
      previewVersioningRefresh: mockPreviewRefresh,
      refreshServer: mockRefreshServer,
    }),
  };
});

// Mock WebSocket hooks used in ServerDetailPage
vi.mock("@/hooks/useWebSocket", () => ({
  subscribeChannels: vi.fn(),
  unsubscribeChannels: vi.fn(),
}));

// Mock ServerDetailPage dependencies if needed
const mockServer = {
  server_id: "srv-123",
  name: "Test Server",
  server_type: "fabric",
  minecraft_version: "1.20.4",
  status: "running",
  group_id: "default",
  port: 25565,
  motd: "Welcome!",
  max_players: 20,
  gamemode: "survival",
  difficulty: "normal",
  min_memory_mb: 1024,
  max_memory_mb: 2048,
  java_args: "-Xmx2G",
  spawn_protection: 16,
  pvp: true,
  enable_command_block: false,
  online_mode: true,
  whitelist: false,
  view_distance: 10,
  simulation_distance: 10,
  provider: null,
  deployment_host: null,
  deployment_port: null,
  deployment_pid: null,
  root_path: null,
  startup_jar: null,
  created_at: "2024-01-01T00:00:00Z",
  updated_at: "2024-01-01T00:00:00Z",
};

const mockStopMutate = vi.fn();

vi.mock("@/server_manager/hooks/useServers", () => ({
  useServerDetail: vi.fn(() => ({
    data: mockServer,
    isLoading: false,
    error: null,
  })),
  useServersList: vi.fn(() => ({ data: [] })),
  useStartServer: vi.fn(() => ({ mutate: mockStartMutate, isPending: false })),
  useStopServer: vi.fn(() => ({ mutate: mockStopMutate, isPending: false })),
  useRestartServer: vi.fn(() => ({ mutate: mockRestartMutate, isPending: false })),
  useDeleteServer: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));

vi.mock("@/server_manager/components/ServerConsole", () => ({
  ServerConsole: () => <div data-testid="server-console">Console</div>,
}));

function renderServerShell(initialPath = "/servers/srv-123/console") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient.setQueryData(["auth", "me"], {
    user_id: "u1",
    username: "admin",
    email: null,
    display_name: "Admin",
    is_active: true,
    roles: ["owner"],
    permissions: ["admin:full"],
    created_at: "",
    last_login_at: null,
  });

  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialPath]}>
        <Routes>
          <Route path="/servers" element={<div data-testid="servers-page">Servers List</div>} />
          <Route
            path="/servers/srv-456/console"
            element={<div data-testid="second-server-page">Second Server</div>}
          />
          <Route path="/servers/:serverId" element={<ServerShell />}>
            <Route path="console" element={<div data-testid="console-page">Console Content</div>} />
            <Route path="files" element={<div data-testid="files-page">Files Content</div>} />
            <Route path="backups" element={<div data-testid="backups-page">Backups Content</div>} />
            <Route path="mods" element={<div data-testid="mods-page">Mods Content</div>} />
            <Route path="plugins" element={<div data-testid="plugins-page">Plugins Content</div>} />
            <Route path="settings" element={<div data-testid="settings-page">Settings Content</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ServerShell", () => {
  beforeEach(() => {
    mockStopMutate.mockClear();
    getServerBranchesMock.mockReset();
    getServerBranchesMock.mockResolvedValue([]);
    getRefreshStateMock.mockReset();
    getRefreshStateMock.mockResolvedValue({ live_commit_sha: null });
    scanLiveChangesMock.mockReset();
    scanLiveChangesMock.mockResolvedValue({ changes: [], auto_commit: null });
    createServerBranchMock.mockReset();
    createServerBranchMock.mockResolvedValue({ id: "b-new", name: "try-fix" });
    createServerCommitMock.mockReset();
    createServerCommitMock.mockResolvedValue({ id: "c-new" });
    mockRestartMutate.mockClear();
    mockStartMutate.mockClear();
    mockPreviewRefresh.mockReset();
    mockPreviewRefresh.mockResolvedValue({
      server_id: "srv-123",
      operation: "deploy",
      preview_id: "0".repeat(64),
      saved_sha: "newsha1111",
      deployed_sha: "oldsha2222",
      entries: [],
    });
    mockRefreshServer.mockReset();
    mockRefreshServer.mockResolvedValue({ status: "ok" });
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, server_type: "fabric" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);
    vi.mocked(useServersList).mockReturnValue({
      data: [],
    } as unknown as ReturnType<typeof useServersList>);
  });

  it("renders top bar, contextual server sidebar with Mods for fabric server", () => {
    renderServerShell("/servers/srv-123/console");

    expect(screen.getByText("onx-manager")).toBeInTheDocument();
    expect(screen.getByText("Back to Servers")).toBeInTheDocument();
    expect(screen.getByText("Server Management")).toBeInTheDocument();

    expect(screen.getByRole("link", { name: "Console" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Files" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Mods" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Settings" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Plugins" })).not.toBeInTheDocument();

    expect(screen.getByTestId("console-page")).toBeInTheDocument();
  });

  it("renders Plugins link (and not Mods) for paper server", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, server_type: "paper" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("link", { name: "Plugins" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Mods" })).not.toBeInTheDocument();
  });

  it("renders both Mods and Plugins links for hybrid (mohist) server", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, server_type: "mohist" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("link", { name: "Mods" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Plugins" })).toBeInTheDocument();
  });

  it("renders neither Mods nor Plugins for vanilla server", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, server_type: "vanilla" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.queryByRole("link", { name: "Mods" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Plugins" })).not.toBeInTheDocument();
  });

  it("defaults to rendering both Mods and Plugins for unknown server type", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, server_type: "custom_loader" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("link", { name: "Mods" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Plugins" })).toBeInTheDocument();
  });

  it("navigates to Files when clicking Files link", async () => {
    const user = userEvent.setup();
    renderServerShell("/servers/srv-123/console");

    await user.click(screen.getByRole("link", { name: "Files" }));
    expect(screen.getByTestId("files-page")).toBeInTheDocument();
  });

  it("navigates to Mods when clicking Mods link", async () => {
    const user = userEvent.setup();
    renderServerShell("/servers/srv-123/console");

    await user.click(screen.getByRole("link", { name: "Mods" }));
    expect(screen.getByTestId("mods-page")).toBeInTheDocument();
  });

  it("navigates to Settings when clicking Settings link", async () => {
    const user = userEvent.setup();
    renderServerShell("/servers/srv-123/console");

    await user.click(screen.getByRole("link", { name: "Settings" }));
    expect(screen.getByTestId("settings-page")).toBeInTheDocument();
  });

  it("navigates back to /servers when clicking back arrow link", async () => {
    const user = userEvent.setup();
    renderServerShell("/servers/srv-123/console");

    await user.click(screen.getByText("Back to Servers"));
    expect(screen.getByTestId("servers-page")).toBeInTheDocument();
  });

  it("renders consistent breadcrumb navigation across server sections", async () => {
    const user = userEvent.setup();
    renderServerShell("/servers/srv-123/console");

    // Breadcrumb on Console
    const breadcrumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(breadcrumb).toBeInTheDocument();
    expect(breadcrumb).toHaveTextContent("Test Server");
    expect(breadcrumb).toHaveTextContent("Console");

    // Navigate to Files and verify breadcrumb updates to Files
    await user.click(screen.getByRole("link", { name: "Files" }));
    expect(breadcrumb).toHaveTextContent("Files");

    // Navigate to Settings and verify breadcrumb updates to Settings
    await user.click(screen.getByRole("link", { name: "Settings" }));
    expect(breadcrumb).toHaveTextContent("Settings");
  });

  it("renders nested breadcrumb navigation for files path and subdirectories", () => {
    renderServerShell("/servers/srv-123/files?path=mods/worldedit");
    const breadcrumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(breadcrumb).toBeInTheDocument();
    expect(breadcrumb).toHaveTextContent("Test Server");
    expect(breadcrumb).toHaveTextContent("Files");
    expect(breadcrumb).toHaveTextContent("mods");
    expect(breadcrumb).toHaveTextContent("worldedit");
  });

  it("renders nested breadcrumb navigation when editing a file in a subdirectory", () => {
    renderServerShell("/servers/srv-123/files?file=mods/worldedit/config.yml");
    const breadcrumb = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(breadcrumb).toBeInTheDocument();
    expect(breadcrumb).toHaveTextContent("Test Server");
    expect(breadcrumb).toHaveTextContent("Files");
    expect(breadcrumb).toHaveTextContent("mods");
    expect(breadcrumb).toHaveTextContent("worldedit");
    expect(breadcrumb).toHaveTextContent("config.yml");

    const modsLink = screen.getByRole("link", { name: "mods" });
    expect(modsLink).toHaveAttribute("href", "/servers/srv-123/files?path=mods");
  });

  it("preserves ?branch= and ?view=live-state in top Files breadcrumb links", () => {
    getServerBranchesMock.mockResolvedValue([
      { name: "main", worktree_path: "/wt/main" },
      { name: "feat-a", worktree_path: "/wt/feat-a" },
    ]);
    renderServerShell("/servers/srv-123/files?file=mods/worldedit/config.yml&branch=feat-a&view=live-state");

    return waitFor(() => {
      const modsLink = screen.getByRole("link", { name: "mods" });
      expect(modsLink).toHaveAttribute(
        "href",
        "/servers/srv-123/files?path=mods&branch=feat-a&view=live-state",
      );
    });
  });

  it("renders Server Identity Strip with name heading, status, and provider badge", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, provider: "docker" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("heading", { name: "Test Server" })).toBeInTheDocument();
    expect(screen.getByText("Online")).toBeInTheDocument();
    const badge = screen.getByTestId("server-provider-badge");
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveTextContent("Container");
    expect(screen.queryByTestId("server-status-capsule")).not.toBeInTheDocument();
    expect(screen.queryByTestId("server-active-players-badge")).not.toBeInTheDocument();
  });

  it("renders File / Host provider badge when provider is local_process", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, provider: "local_process" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    const badge = screen.getByTestId("server-provider-badge");
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveTextContent("File / Host");
  });

  it("shows Start button when server is stopped", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, status: "stopped" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("button", { name: "Start" })).toBeInTheDocument();
  });

  it("shows Stop and Restart buttons when server is running and uses two-click Sure? confirm without modal", async () => {
    const user = userEvent.setup();
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, status: "running" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("button", { name: "Restart" })).toBeInTheDocument();
    const stopBtn = screen.getByRole("button", { name: "Stop" });
    expect(stopBtn).toBeInTheDocument();

    // First click arms inline "Sure?" without opening a blocking modal
    await user.click(stopBtn);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockStopMutate).not.toHaveBeenCalled();
    expect(stopBtn).toHaveTextContent("Sure?");

    // Second click triggers stop immediately
    await user.click(stopBtn);
    expect(mockStopMutate).toHaveBeenCalledWith("srv-123");
  });

  it("shows Stop button while status is STARTING", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, status: "starting" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");

    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restart" })).not.toBeInTheDocument();
  });

  it("provides skip-to-content link as first focusable element targeting main in ServerShell", () => {
    renderServerShell("/servers/srv-123/console");
    const skipLink = screen.getByRole("link", { name: "Skip to content" });
    expect(skipLink).toBeInTheDocument();
    expect(skipLink).toHaveAttribute("href", "#main-content");

    const focusable = document.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    );
    expect(focusable[0]).toBe(skipLink);

    const main = document.getElementById("main-content");
    expect(main).toBeInTheDocument();
    expect(main).toHaveAttribute("tabindex", "-1");

    skipLink.click();
    expect(document.activeElement).toBe(main);
  });

  it("filters Docker bridge IP in header copy control and copies playable join address, honoring public_address", async () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: {
        ...mockServer,
        deployment_host: "172.18.0.5",
        deployment_port: 25565,
        port: 25565,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    const user = userEvent.setup();
    const writeTextSpy = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    renderServerShell("/servers/srv-123/console");

    const header = screen.getByTestId("server-context-header");
    expect(header).toHaveTextContent("localhost:25565");
    expect(header).not.toHaveTextContent("172.18.0.5");
    expect(header.textContent).not.toContain("undefined");
    expect(header.textContent).not.toContain("null");

    const copyBtn = screen.getByTestId("server-header-copy-address");
    await user.click(copyBtn);
    expect(writeTextSpy).toHaveBeenCalledWith("localhost:25565");
  });

  it("renders pending settings restart notice banner when pending_settings_branch is pending", () => {
    vi.mocked(useServerDetail).mockReturnValue({
      data: {
        ...mockServer,
        status: "running",
        pending_settings_branch: {
          branch_name: "settings-pending-1",
          status: "pending",
        },
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);

    renderServerShell("/servers/srv-123/console");
    expect(screen.getByTestId("pending-settings-banner")).toBeInTheDocument();
    expect(screen.getByTestId("pending-settings-restart-btn")).toBeInTheDocument();
  });

  it("renders server quick navigation tab bar with lg:hidden container class to avoid double navigation on desktop", () => {
    renderServerShell("/servers/srv-123/console");
    const quickNav = screen.getByRole("navigation", { name: "Server quick navigation" });
    const quickNavContainer = quickNav.parentElement;
    expect(quickNavContainer).not.toBeNull();
    expect(quickNavContainer?.className).toContain("lg:hidden");
  });

  it("keeps power actions aligned on the same wrappable row as server identity rather than stacking below lg", () => {
    renderServerShell("/servers/srv-123/console");
    const primaryRow = screen.getByTestId("server-header-primary-row");
    expect(primaryRow.className).toContain("flex-wrap");
    expect(primaryRow.className).toContain("justify-between");
    expect(primaryRow.className).not.toContain("flex-col");

    const powerActions = screen.getByTestId("server-header-power-actions");
    expect(powerActions.className).toContain("shrink-0");
    expect(powerActions.className).not.toContain("border-t");
  });

  it("renders viewport flex column chain on main workspace and inner container", () => {
    renderServerShell("/servers/srv-123/console");
    const main = document.getElementById("main-content");
    expect(main).not.toBeNull();
    expect(main?.className).toContain("flex");
    expect(main?.className).toContain("flex-col");
    expect(main?.className).toContain("flex-1");
    expect(main?.className).toContain("min-h-0");

    const innerWrapper = main?.firstElementChild as HTMLElement;
    expect(innerWrapper).not.toBeNull();
    expect(innerWrapper.className).toContain("flex");
    expect(innerWrapper.className).toContain("flex-col");
    expect(innerWrapper.className).toContain("flex-1");
    expect(innerWrapper.className).toContain("min-h-0");
  });

  describe("mode-based navigation gating in ServerShell", () => {
    it("hides both Git & Versioning quick nav pill and sidebar Git & Versioning when server mode is simple", () => {
      vi.mocked(useServerDetail).mockReturnValue({
        data: { ...mockServer, mode: "simple" },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useServerDetail>);

      renderServerShell("/servers/srv-123/console");

      // Sidebar link
      expect(screen.queryByRole("link", { name: /Git & Versioning/i })).not.toBeInTheDocument();

      // Quick nav pill
      const quickNav = screen.getByRole("navigation", { name: "Server quick navigation" });
      expect(within(quickNav).queryByRole("link", { name: /Quick Git & Versioning/i })).not.toBeInTheDocument();
    });

    it("renders both Git & Versioning quick nav pill and sidebar Git & Versioning when server mode is advanced", () => {
      vi.mocked(useServerDetail).mockReturnValue({
        data: { ...mockServer, mode: "advanced" },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useServerDetail>);

      renderServerShell("/servers/srv-123/console");

      // Sidebar link
      const sidebarNav = screen.getByRole("navigation", { name: "Server sections" });
      expect(within(sidebarNav).getByRole("link", { name: /Git & Versioning/i })).toBeInTheDocument();

      // Quick nav pill
      const quickNav = screen.getByRole("navigation", { name: "Server quick navigation" });
      expect(within(quickNav).getByRole("link", { name: /Quick Git & Versioning/i })).toBeInTheDocument();
    });

    it("treats missing mode or invalid mode as simple and hides both versioning navigation elements", () => {
      vi.mocked(useServerDetail).mockReturnValue({
        data: { ...mockServer, mode: undefined },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useServerDetail>);

      renderServerShell("/servers/srv-123/console");

      expect(screen.queryByRole("link", { name: /Git & Versioning/i })).not.toBeInTheDocument();
      const quickNav = screen.getByRole("navigation", { name: "Server quick navigation" });
      expect(within(quickNav).queryByRole("link", { name: /Quick Git & Versioning/i })).not.toBeInTheDocument();
    });
  });

  describe("branch selector", () => {
    const branches = [
      {
        id: "b-main",
        server_id: "srv-123",
        name: "main",
        head_commit_id: "a".repeat(40),
        created_at: "2024-01-01T00:00:00Z",
        is_protected: true,
        worktree_path: "/data/.onx/worktrees/main",
        worktree_locked: false,
      },
      {
        id: "b-dev",
        server_id: "srv-123",
        name: "dev",
        head_commit_id: "b".repeat(40),
        created_at: "2024-01-01T00:00:00Z",
        is_protected: false,
        worktree_path: "/data/.onx/worktrees/dev",
        worktree_locked: false,
      },
    ];

    it("renders the branch selector for a Git-backed advanced server and selects a branch", async () => {
      const user = userEvent.setup();
      getServerBranchesMock.mockResolvedValue(branches);
      vi.mocked(useServerDetail).mockReturnValue({
        data: { ...mockServer, mode: "advanced" },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useServerDetail>);

      renderServerShell("/servers/srv-123/files?branch=dev");

      const select = await screen.findByTestId("branch-switcher-select");
      await waitFor(() => expect(select).toHaveValue("dev"));
      expect(screen.getByTestId("branch-selector")).toHaveTextContent("Sandbox");
      expect(within(select).getByRole("option", { name: "main" })).toBeInTheDocument();
      expect(within(select).getByRole("option", { name: "dev" })).toBeInTheDocument();

      await user.selectOptions(select, "main");
      await waitFor(() => expect(select).toHaveValue("main"));
      expect(screen.getByTestId("branch-selector")).toHaveTextContent("Production");
    });

    it("hides the branch selector for simple servers and DB-only advanced servers", () => {
      vi.mocked(useServerDetail).mockReturnValue({
        data: { ...mockServer, mode: "simple" },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useServerDetail>);
      const { unmount } = renderServerShell("/servers/srv-123/files");
      expect(screen.queryByTestId("branch-selector")).not.toBeInTheDocument();
      unmount();

      getServerBranchesMock.mockResolvedValue([
        {
          id: "b-main",
          server_id: "srv-123",
          name: "main",
          head_commit_id: null,
          created_at: "2024-01-01T00:00:00Z",
          worktree_path: null,
          worktree_locked: false,
        },
      ]);
      vi.mocked(useServerDetail).mockReturnValue({
        data: { ...mockServer, mode: "advanced" },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useServerDetail>);

      renderServerShell("/servers/srv-123/files");
      expect(screen.queryByTestId("branch-selector")).not.toBeInTheDocument();
    });
  });

  describe("server switcher", () => {
    it("renders only the heading when there is no other server to switch to", () => {
      renderServerShell("/servers/srv-123/console");

      expect(screen.getByRole("heading", { name: "Test Server" })).toBeInTheDocument();
      expect(screen.queryByTestId("server-switcher-anchor")).not.toBeInTheDocument();
      expect(screen.queryByTestId("server-switcher-trigger")).not.toBeInTheDocument();
      expect(screen.queryByTestId("server-switcher-menu")).not.toBeInTheDocument();
    });

    it("renders a unified table-style menu with adaptive text, status dots, and navigation", async () => {
      const user = userEvent.setup();
      vi.mocked(useServersList).mockReturnValue({
        data: [
          mockServer,
          {
            ...mockServer,
            server_id: "srv-456",
            name: "Second Server",
            status: "stopped",
          },
          {
            ...mockServer,
            server_id: "srv-789",
            name: "Third",
            status: "running",
          },
          {
            ...mockServer,
            server_id: "srv-999",
            name: "A Very Long Server Name",
            status: "starting",
          },
        ],
      } as unknown as ReturnType<typeof useServersList>);

      renderServerShell("/servers/srv-123/console");

      expect(screen.getByRole("heading", { name: "Test Server" })).toBeInTheDocument();
      const anchor = screen.getByTestId("server-switcher-anchor");
      expect(anchor).toHaveClass(
        "relative",
        "inline-flex",
        "items-center",
        "gap-1.5",
        "px-2",
        "py-0.5",
        "transition-colors",
        "rounded-md",
        "border",
        "border-transparent",
        "hover:border-border-subtle",
        "hover:bg-surface-hover",
        "has-[:focus-visible]:ring-2",
        "has-[:focus-visible]:ring-border-focus",
      );
      expect(anchor).not.toHaveClass("rounded-b-none");
      expect(anchor).not.toHaveClass("bg-surface-card");
      expect(within(anchor).getByRole("heading", { name: "Test Server" })).toBeInTheDocument();

      const trigger = screen.getByTestId("server-switcher-trigger");
      expect(trigger).toHaveAttribute("aria-haspopup", "menu");
      expect(trigger).toHaveAttribute("aria-expanded", "false");
      expect(trigger).toHaveAttribute("aria-label", "Switch server");
      expect(trigger).toHaveClass(
        "inline-flex",
        "h-5",
        "w-5",
        "shrink-0",
        "items-center",
        "justify-center",
        "text-text-muted",
        "transition-colors",
        "hover:text-text-primary",
        "focus-visible:outline-hidden",
        "after:absolute",
        "after:inset-0",
        "after:content-['']",
      );
      expect(trigger).not.toHaveClass("border");
      expect(trigger).not.toHaveClass("rounded-md");
      expect(trigger).not.toHaveClass("bg-surface-muted");

      await user.click(trigger);

      expect(trigger).toHaveAttribute("aria-expanded", "true");
      expect(anchor).toHaveClass(
        "rounded-t-md",
        "rounded-b-none",
        "border-border-subtle",
        "bg-surface-card",
      );
      expect(anchor).not.toHaveClass("rounded-md");

      const menu = screen.getByTestId("server-switcher-menu");
      expect(within(anchor).getByTestId("server-switcher-menu")).toBeInTheDocument();
      expect(menu).toHaveClass(
        "absolute",
        "left-0",
        "right-0",
        "top-full",
        "-mt-px",
        "z-40",
        "w-full",
        "overflow-hidden",
        "rounded-b-md",
        "rounded-t-none",
        "border",
        "border-border-subtle",
        "bg-surface-card",
        "shadow-lg",
        "divide-y",
        "divide-border-subtle",
      );
      expect(menu).not.toHaveClass("w-auto");
      expect(menu).not.toHaveClass("min-w-[160px]");
      expect(menu).not.toHaveClass("max-w-[280px]");
      expect(menu).not.toHaveClass("mt-1");
      expect(menu).not.toHaveClass("p-1");
      expect(within(menu).queryByText("Test Server")).not.toBeInTheDocument();
      expect(within(menu).queryByText(/\(Offline\)|\(Online\)/)).not.toBeInTheDocument();

      const mediumServer = within(menu).getByRole("menuitem", { name: "Second Server" });
      expect(mediumServer).toHaveAttribute("title", "Second Server — Offline");
      expect(mediumServer).toHaveClass(
        "flex",
        "w-full",
        "items-center",
        "justify-between",
        "gap-2",
        "px-2",
        "py-1.5",
        "text-left",
        "font-semibold",
        "tracking-tight",
        "text-text-primary",
        "transition-colors",
        "hover:bg-surface-hover",
        "focus-visible:bg-surface-hover",
        "focus-visible:outline-hidden",
        "text-xs",
        "leading-4",
      );
      const mediumName = within(mediumServer).getByText("Second Server");
      expect(mediumServer.firstElementChild).toBe(mediumName);
      expect(mediumName).toHaveClass("min-w-0", "flex-1", "truncate");
      const mediumDot = mediumServer.querySelector("span[aria-hidden='true']");
      expect(mediumServer.lastElementChild).toBe(mediumDot);
      expect(mediumDot).toHaveAttribute("aria-hidden", "true");
      expect(mediumDot).toHaveClass(
        "h-2",
        "w-2",
        "shrink-0",
        "rounded-full",
        "bg-text-muted/35",
        "ring-border-strong",
      );

      const shortServer = within(menu).getByRole("menuitem", { name: "Third" });
      expect(shortServer).toHaveClass("text-sm", "leading-5");
      expect(within(shortServer).getByText("Third")).toHaveClass("truncate");
      expect(shortServer.lastElementChild).toHaveClass("bg-status-success");

      const longServer = within(menu).getByRole("menuitem", {
        name: "A Very Long Server Name",
      });
      expect(longServer).toHaveClass("text-[11px]", "leading-4");
      expect(within(longServer).getByText("A Very Long Server Name")).toHaveClass("truncate");
      expect(longServer.lastElementChild).toHaveClass("bg-status-warning");

      await user.click(mediumServer);

      expect(await screen.findByTestId("second-server-page")).toBeInTheDocument();
      expect(screen.queryByTestId("server-switcher-menu")).not.toBeInTheDocument();
    });

    it("closes the menu on Escape and outside mousedown", async () => {
      const user = userEvent.setup();
      vi.mocked(useServersList).mockReturnValue({
        data: [
          mockServer,
          {
            ...mockServer,
            server_id: "srv-456",
            name: "Second Server",
            status: "stopped",
          },
        ],
      } as unknown as ReturnType<typeof useServersList>);

      renderServerShell("/servers/srv-123/console");

      const trigger = screen.getByTestId("server-switcher-trigger");
      await user.click(trigger);
      expect(screen.getByTestId("server-switcher-menu")).toBeInTheDocument();

      await user.keyboard("{Escape}");
      expect(screen.queryByTestId("server-switcher-menu")).not.toBeInTheDocument();
      expect(trigger).toHaveAttribute("aria-expanded", "false");

      await user.click(trigger);
      expect(screen.getByTestId("server-switcher-menu")).toBeInTheDocument();

      await user.click(document.body);
      expect(screen.queryByTestId("server-switcher-menu")).not.toBeInTheDocument();
      expect(trigger).toHaveAttribute("aria-expanded", "false");
    });
  });

  it("renders per-server Backups link pointing to /servers/<id>/backups inside ServerShell", () => {
    renderServerShell("/servers/srv-123/console");
    const backupsLink = screen.getByRole("link", { name: "Backups" });
    expect(backupsLink).toHaveAttribute("href", "/servers/srv-123/backups");
  });

  it("renders Backups breadcrumb when navigating to /servers/<id>/backups", () => {
    renderServerShell("/servers/srv-123/backups");
    expect(screen.getByRole("navigation", { name: "Breadcrumb" })).toHaveTextContent("Backups");
  });

  it("falls back to cached servers list name instead of raw UUID while detail is loading", () => {
    const uuid = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4";
    vi.mocked(useServerDetail).mockReturnValue({
      data: undefined,
      isLoading: true,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);
    vi.mocked(useServersList).mockReturnValue({
      data: [
        {
          server_id: uuid,
          name: "Cached Survival Realm",
          status: "running",
          server_type: "paper",
        },
      ],
    } as unknown as ReturnType<typeof useServersList>);

    renderServerShell(`/servers/${uuid}/console`);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Cached Survival Realm");
    expect(screen.queryByText(uuid)).not.toBeInTheDocument();
  });

  it("renders loading skeleton instead of raw UUID when detail and list cache are both empty", () => {
    const uuid = "f0e1d2c3b4a5f0e1d2c3b4a5f0e1d2c3";
    vi.mocked(useServerDetail).mockReturnValue({
      data: undefined,
      isLoading: true,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);
    vi.mocked(useServersList).mockReturnValue({
      data: [],
    } as unknown as ReturnType<typeof useServersList>);

    renderServerShell(`/servers/${uuid}/console`);
    expect(screen.getByTestId("server-name-skeleton")).toBeInTheDocument();
    expect(screen.queryByText(uuid)).not.toBeInTheDocument();
  });

  function mockDirtyUnprotectedMain(status = "running") {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, mode: "advanced", status },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);
    getServerBranchesMock.mockResolvedValue([
      {
        id: "b-main",
        server_id: "srv-123",
        name: "main",
        head_commit_id: "newsha1111",
        is_protected: false,
        worktree_path: "/wt/main",
      },
    ]);
    getRefreshStateMock.mockResolvedValue({ live_commit_sha: "oldsha2222" });
    scanLiveChangesMock.mockResolvedValue({
      changes: [{ path: "server.properties" }],
      auto_commit: null,
    });
  }

  it("shows a pending dot and a two-choice popover on Restart with dirty unprotected main", async () => {
    const user = userEvent.setup();
    mockDirtyUnprotectedMain();
    renderServerShell("/servers/srv-123/console");

    const indicator = await screen.findByRole("button", { name: "Uncommitted changes" });
    expect(indicator).toHaveAttribute("data-testid", "main-pending-dot");
    expect(indicator).toBeEnabled();

    await user.click(
      within(screen.getByTestId("server-header-power-actions")).getByRole("button", {
        name: "Restart",
      }),
    );
    const popover = await screen.findByTestId("main-pending-popover");
    expect(popover).toHaveTextContent("Uncommitted changes");
    expect(popover).toHaveTextContent("main");
    expect(within(popover).getByRole("button", { name: "Commit & Restart" })).toBeInTheDocument();
    expect(within(popover).getByRole("button", { name: "Restart Anyway" })).toBeInTheDocument();
    // Sandbox moved out of the power flow: no branch creation controls here.
    expect(within(popover).queryByTestId("main-pending-branch-input")).not.toBeInTheDocument();
    expect(within(popover).queryByRole("button", { name: "Test in Branch" })).not.toBeInTheDocument();
    expect(mockRestartMutate).not.toHaveBeenCalled();

    await user.click(
      within(popover).getByRole("button", { name: "Commit & Restart" }),
    );
    await waitFor(() => {
      expect(createServerCommitMock).toHaveBeenCalledWith("srv-123", {
        message: "Commit changes on main",
        branch_name: "main",
      });
    });
    await waitFor(() =>
      expect(mockRestartMutate).toHaveBeenCalledWith("srv-123", expect.anything()),
    );
    expect(mockRestartMutate).not.toHaveBeenCalledWith(
      expect.objectContaining({ lastCommit: true }),
      expect.anything(),
    );
  });

  it("restarts on the last commit with Restart Anyway, creating no branch and preserving dirty changes", async () => {
    const user = userEvent.setup();
    mockDirtyUnprotectedMain();
    renderServerShell("/servers/srv-123/console");

    await user.click(
      within(await screen.findByTestId("server-header-power-actions")).getByRole("button", {
        name: "Restart",
      }),
    );
    const popover = await screen.findByTestId("main-pending-popover");
    await user.click(
      within(popover).getByRole("button", { name: "Restart Anyway" }),
    );

    await waitFor(() =>
      expect(mockRestartMutate).toHaveBeenCalledWith(
        { serverId: "srv-123", lastCommit: true },
        expect.anything(),
      ),
    );
    expect(createServerCommitMock).not.toHaveBeenCalled();
    expect(createServerBranchMock).not.toHaveBeenCalled();
    expect(screen.queryByTestId("main-pending-popover")).not.toBeInTheDocument();
    // Dirty workspace is preserved: the uncommitted-changes indicator remains.
    expect(screen.getByTestId("main-pending-dot")).toBeInTheDocument();
  });

  it("offers Commit & Start / Start on Last Commit for a stopped dirty main server", async () => {
    const user = userEvent.setup();
    mockDirtyUnprotectedMain("stopped");
    renderServerShell("/servers/srv-123/console");

    await user.click(
      within(await screen.findByTestId("server-header-power-actions")).getByRole("button", {
        name: "Start",
      }),
    );
    const popover = await screen.findByTestId("main-pending-popover");
    expect(within(popover).getByRole("button", { name: "Commit & Start" })).toBeInTheDocument();
    expect(
      within(popover).getByRole("button", { name: "Start on Last Commit" }),
    ).toBeInTheDocument();
    expect(mockStartMutate).not.toHaveBeenCalled();

    await user.click(
      within(popover).getByRole("button", { name: "Start on Last Commit" }),
    );
    await waitFor(() =>
      expect(mockStartMutate).toHaveBeenCalledWith(
        { serverId: "srv-123", lastCommit: true },
        expect.anything(),
      ),
    );
    expect(createServerCommitMock).not.toHaveBeenCalled();
    expect(createServerBranchMock).not.toHaveBeenCalled();
  });

  it("commits on main with message 'Commit changes on main' before Commit & Start", async () => {
    const user = userEvent.setup();
    mockDirtyUnprotectedMain("stopped");
    renderServerShell("/servers/srv-123/console");

    await user.click(
      within(await screen.findByTestId("server-header-power-actions")).getByRole("button", {
        name: "Start",
      }),
    );
    const popover = await screen.findByTestId("main-pending-popover");
    await user.click(
      within(popover).getByRole("button", { name: "Commit & Start" }),
    );

    await waitFor(() => {
      expect(createServerCommitMock).toHaveBeenCalledWith("srv-123", {
        message: "Commit changes on main",
        branch_name: "main",
      });
    });
    await waitFor(() =>
      expect(mockStartMutate).toHaveBeenCalledWith("srv-123", expect.anything()),
    );
  });

  function mockCleanUnappliedMain() {
    vi.mocked(useServerDetail).mockReturnValue({
      data: { ...mockServer, mode: "advanced" },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useServerDetail>);
    getServerBranchesMock.mockResolvedValue([
      {
        id: "b-main",
        server_id: "srv-123",
        name: "main",
        head_commit_id: "newsha1111",
        is_protected: false,
        worktree_path: "/wt/main",
      },
    ]);
    getRefreshStateMock.mockResolvedValue({
      live_commit_sha: "oldsha2222",
      main_sync_state: "sync",
    });
    scanLiveChangesMock.mockResolvedValue({ changes: [], auto_commit: null });
  }

  it("restarts immediately with no popover when main is clean but unapplied", async () => {
    const user = userEvent.setup();
    mockCleanUnappliedMain();
    renderServerShell("/servers/srv-123/console");

    await user.click(
      within(await screen.findByTestId("server-header-power-actions")).getByRole("button", {
        name: "Restart",
      }),
    );
    await waitFor(() =>
      expect(mockRestartMutate).toHaveBeenCalledWith("srv-123", expect.anything()),
    );
    expect(screen.queryByTestId("main-pending-popover")).not.toBeInTheDocument();
  });

  it("opens the conflict modal when Restart reports a live sync conflict", async () => {
    const user = userEvent.setup();
    mockCleanUnappliedMain();
    mockRestartMutate.mockImplementationOnce(
      (_id: string, opts?: { onError?: (err: unknown) => void }) => {
        opts?.onError?.(
          Object.assign(new Error("Live files conflict with main."), {
            code: "LIVE_SYNC_CONFLICT",
          }),
        );
      },
    );
    renderServerShell("/servers/srv-123/console");

    await user.click(
      within(await screen.findByTestId("server-header-power-actions")).getByRole("button", {
        name: "Restart",
      }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply changes and restart server" })).toBeInTheDocument();
  });
});
