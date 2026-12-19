import { describe, it, expect, beforeEach, vi } from "vitest";
import { act, render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { TopBar } from "./TopBar";
import { createAuthenticatedApi } from "@/services/api";
import { useAuthStore } from "@/stores/authStore";
import { useUIStore } from "@/stores/uiStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { toast } from "@/stores/toastStore";

vi.mock("@/stores/toastStore", () => ({ toast: vi.fn() }));

function renderTopBar() {
  return render(
    <MemoryRouter>
      <Routes>
        <Route path="/" element={<TopBar />} />
        <Route path="/login" element={<p>Sign in route</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

function setAuth() {
  useAuthStore.setState({
    isAuthenticated: true,
  });
}

const originalLogout = useAuthStore.getState().logout;

describe("TopBar", () => {
  beforeEach(() => {
    delete window.onxDesktop;
    vi.mocked(toast).mockClear();
    useAuthStore.setState({
      isAuthenticated: false,
      logout: originalLogout,
    });
    useUIStore.setState({
      sidebarOpen: true,
      mobileSidebarOpen: false,
      theme: "light",
      skin: "graphite",
      accent: "theme",
    });
    useOperationStore.getState().reset();
  });

  it("rechecks offline host status and responds to browser connectivity", async () => {
    useAuthStore.setState({ isAuthenticated: true });
    const checked_at = new Date().toISOString();
    const check = vi.spyOn(createAuthenticatedApi(), "connectivity")
      .mockResolvedValueOnce({ online: false, checked_at, latency_ms: null })
      .mockResolvedValue({ online: true, checked_at, latency_ms: 42 });
    try {
      renderTopBar();
      fireEvent.click(await screen.findByRole("button", { name: /Internet: Offline/ }));
      expect(check).toHaveBeenLastCalledWith(true);
      expect(await screen.findByTitle(/Internet: Online \(42 ms\)/)).toBeInTheDocument();
      fireEvent(window, new Event("offline"));
      expect(screen.getByText("Offline")).toBeInTheDocument();
      fireEvent(window, new Event("online"));
      expect(await screen.findByText("Online")).toBeInTheDocument();
      expect(check).toHaveBeenCalledTimes(3);
    } finally {
      check.mockRestore();
    }
  });

  it("renders app title", () => {
    renderTopBar();
    expect(screen.getByText("onx-manager")).toBeInTheDocument();
  });

  it("shows hamburger and logout without appearance controls when authenticated with no active operations", () => {
    setAuth();
    renderTopBar();
    expect(screen.getByLabelText("Close sidebar")).toBeInTheDocument();
    expect(screen.queryByLabelText("Toggle theme")).not.toBeInTheDocument();
    expect(screen.getByText("Logout")).toBeInTheDocument();

    expect(screen.queryByLabelText("Toggle skin")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Appearance options")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Background Operations")).not.toBeInTheDocument();
    expect(screen.queryByTestId("deployment-profile-badge")).not.toBeInTheDocument();
  });

  it("hides hamburger and logout when not authenticated", () => {
    renderTopBar();
    expect(screen.queryByLabelText("Close sidebar")).not.toBeInTheDocument();
    expect(screen.queryByText("Logout")).not.toBeInTheDocument();
  });

  it("waits for the server to revoke the session before leaving the panel", async () => {
    setAuth();
    let resolveLogout!: () => void;
    useAuthStore.setState({ logout: () => new Promise((resolve) => { resolveLogout = resolve; }) });
    renderTopBar();
    fireEvent.click(screen.getByRole("button", { name: "Logout" }));
    expect(screen.getByRole("button", { name: "Logging out..." })).toBeDisabled();
    expect(screen.queryByText("Sign in route")).not.toBeInTheDocument();
    await act(async () => resolveLogout());
    expect(screen.getByText("Sign in route")).toBeInTheDocument();
  });

  it("leaves the panel reachable and reports an unconfirmed revocation when offline", async () => {
    setAuth();
    useAuthStore.setState({ logout: async () => { throw new TypeError("Failed to fetch"); } });
    renderTopBar();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Logout" })));
    expect(screen.queryByText("Sign in route")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Logout" })).toBeEnabled();
    expect(toast).toHaveBeenCalledWith("error", "Logout Failed", expect.stringContaining("not confirmed revoked"));
  });

  it("opens Operation Inbox popover with readable task names and opens OperationDetailsModal on selection", () => {
    setAuth();
    useOperationStore.setState({
      operations: {
        "op-1": {
          id: "op-1",
          type: "MODPACK_INSTALL",
          target_type: "server",
          target_id: "srv-1",
          actor_id: null,
          status: "RUNNING",
          idempotency_key: null,
          current_step_id: "INSTALL_MODPACK",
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
          metadata: { server_name: "Survival" },
        },
        "op-2": {
          id: "op-2",
          type: "BACKUP_CREATE",
          target_type: "server",
          target_id: "srv-1",
          actor_id: null,
          status: "FAILED",
          idempotency_key: null,
          current_step_id: null,
          last_event_seq: 2,
          failure_code: "DISK_FULL",
          error_message: "Disk full",
          cancellation_requested: false,
          timeout_seconds: 600,
          created_at: "2026-11-22T00:00:00Z",
          started_at: "2026-11-22T00:00:00Z",
          finished_at: "2026-11-22T00:01:00Z",
          elapsed_ms: 60000,
          steps: [],
          metadata: {},
        },
      },
    });
    renderTopBar();

    const opBtn = screen.getByLabelText("Background Operations");
    expect(opBtn).toHaveTextContent("Running (1)");
    fireEvent.click(opBtn);

    expect(screen.getByTestId("operation-inbox-popover")).toBeInTheDocument();
    const modpackItem = screen.getByRole("menuitem", { name: /Modpack Install/i });
    expect(modpackItem).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /^Create Backup/i })).toBeInTheDocument();

    fireEvent.click(modpackItem);
    expect(useOperationStore.getState().activeDetailsId).toBe("op-1");
    expect(screen.queryByTestId("operation-inbox-popover")).not.toBeInTheDocument();

    const failed = useOperationStore.getState().operations["op-2"];
    act(() => useOperationStore.getState().setOperation({ ...failed, id: "op-3", status: "COMPLETED", created_at: "2026-11-24T00:00:00Z" }));
    fireEvent.click(opBtn);
    expect(screen.queryByRole("menuitem", { name: "Dismiss Modpack Install" })).not.toBeInTheDocument();
    // Superseded older failure (op-2) was auto-dismissed; only op-3 remains.
    expect(useOperationStore.getState().dismissedOperations.has("op-2")).toBe(true);
    fireEvent.click(screen.getByRole("menuitem", { name: "Dismiss Create Backup" }));
    // A refresh of the dismissed entry must not put it back in the inbox.
    act(() => useOperationStore.getState().setOperation(failed));
    expect(screen.queryByRole("menuitem", { name: "Dismiss Create Backup" })).not.toBeInTheDocument();
    const clearBtn = screen.queryByRole("menuitem", { name: "Clear finished" });
    if (clearBtn) fireEvent.click(clearBtn);
    expect(screen.queryByRole("menuitem", { name: "Clear finished" })).not.toBeInTheDocument();
    expect(opBtn).toHaveTextContent("Running (1)");
    act(() => useOperationStore.getState().setOperation({
      ...useOperationStore.getState().operations["op-1"], status: "FAILED",
    }));
    expect(opBtn).toHaveTextContent("Failed (1)");
    fireEvent.click(screen.getByRole("menuitem", { name: "Dismiss Modpack Install" }));
    expect(screen.queryByLabelText("Background Operations")).not.toBeInTheDocument();
  });

  it("renders human-readable labels for merge, branch, apply, and power operations", () => {
    setAuth();
    const base = {
      target_type: "server",
      target_id: "srv-1",
      actor_id: null,
      status: "RUNNING" as const,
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
    };
    useOperationStore.setState({
      operations: {
        "op-merge": { ...base, id: "op-merge", type: "MERGE_BRANCH", metadata: { kind: "merge_branch" } },
        "op-branch": { ...base, id: "op-branch", type: "CREATE_BRANCH", metadata: { kind: "create_branch" } },
        "op-apply": { ...base, id: "op-apply", type: "SERVER_UPGRADE", metadata: { kind: "live_refresh" } },
        "op-start": { ...base, id: "op-start", type: "START_SERVER", metadata: { kind: "start_server" } },
        "op-github": { ...base, id: "op-github", type: "GITHUB_SYNC", metadata: {} },
      },
    });
    renderTopBar();

    const opBtn = screen.getByLabelText("Background Operations");
    expect(opBtn).toHaveTextContent("Running (5)");
    fireEvent.click(opBtn);

    expect(screen.getByRole("menuitem", { name: /Merge Branch/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /Create Branch/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /Syncing main/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /Start Server/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /GitHub Sync/i })).toBeInTheDocument();
  });

  it("hides Switch Connection button in a standard web browser", () => {
    setAuth();
    renderTopBar();
    expect(screen.queryByRole("button", { name: "Switch Connection" })).not.toBeInTheDocument();
  });

  it("renders a keyboard-accessible Switch Connection control in Electron Desktop and invokes the narrow bridge", async () => {
    const switchConnection = vi.fn().mockResolvedValue(undefined);
    window.onxDesktop = {
      isDesktop: true,
      platform: "linux",
      switchConnection,
    };
    renderTopBar();

    const switchBtn = screen.getByRole("button", { name: "Switch Connection" });
    expect(switchBtn).toBeInTheDocument();
    expect(switchBtn).toHaveAttribute("type", "button");
    await act(async () => {
      fireEvent.click(switchBtn);
    });
    expect(switchConnection).toHaveBeenCalledTimes(1);
  });

  it("shows Disk full failure reason separately when failed operation metadata names server and branch", () => {
    setAuth();
    useOperationStore.setState({
      operations: {
        "op-disk-full": {
          id: "op-disk-full",
          type: "SERVER_UPGRADE",
          target_type: "server",
          target_id: "srv-1",
          actor_id: null,
          status: "FAILED",
          idempotency_key: null,
          current_step_id: "STAGE_FILES",
          last_event_seq: 7,
          failure_code: "DISK_FULL",
          error_message: "Disk full",
          cancellation_requested: false,
          timeout_seconds: 600,
          created_at: "2026-12-12T17:35:56Z",
          started_at: "2026-12-12T17:35:56Z",
          finished_at: "2026-12-12T17:36:56Z",
          elapsed_ms: 60000,
          steps: [],
          metadata: {
            kind: "live_refresh",
            server_name: "Survival",
            branch: "main",
          },
        },
      },
    });
    renderTopBar();

    const opBtn = screen.getByLabelText("Background Operations");
    expect(opBtn).toHaveTextContent("Failed (1)");
    fireEvent.click(opBtn);

    const popover = screen.getByTestId("operation-inbox-popover");
    const menuItem = screen.getByRole("menuitem", { name: /^Syncing main/ });
    expect(menuItem).toHaveTextContent("Syncing main");
    expect(screen.queryByText("GitHub Sync")).not.toBeInTheDocument();

    const subtitle = screen.getByText("Survival · branch main");
    expect(subtitle).toBeInTheDocument();

    const reason = screen.getByText("Disk full");
    expect(reason).toHaveAttribute("title", "Disk full");
    expect(reason).not.toBe(subtitle);
    expect(menuItem).toHaveTextContent("Survival · branch main");
    expect(menuItem).toHaveTextContent("Disk full");
    expect(menuItem).toHaveTextContent("Failed");
    expect(popover).toHaveTextContent("Disk full");
  });
});
