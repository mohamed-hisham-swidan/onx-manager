import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useOperationStore } from "@/operations/stores/operationStore";
import { ServerVersioningPage } from "./ServerVersioningPage";
import type {
  ServerMode,
} from "@/server_manager/types";
import { useToastStore } from "@/stores/toastStore";

const mockAuthState = {
  canViewVersioning: true,
  canVersioning: true,
};

vi.mock("@/hooks/useAuthPermissions", () => ({
  useAuthPermissions: () => ({
    canViewVersioning: () => mockAuthState.canViewVersioning,
    canVersioning: () => mockAuthState.canVersioning,
  }),
}));

const mockApi = {
  getServer: vi.fn(),
  getServerBranches: vi.fn(),
  createServerBranch: vi.fn(),
  deleteServerBranch: vi.fn(),
  archiveBranch: vi.fn(),
  getServerCommits: vi.fn(),
  createServerCommit: vi.fn(),
  diffCommits: vi.fn(),
  getVersioningSettings: vi.fn(),
  updateVersioningSettings: vi.fn(),
  getServerTags: vi.fn().mockResolvedValue([]),
  createTag: vi.fn(),
  getLiveChanges: vi.fn().mockResolvedValue({ changes: [], auto_commit: null }),
  getBranchProtection: vi.fn().mockResolvedValue({ is_protected: false, policy: null }),
  getRefreshState: vi.fn(),
  refreshServer: vi.fn(),
  rollbackRefresh: vi.fn(),
  confirmUpgrade: vi.fn(),
  releaseRefreshPins: vi.fn(),
  previewVersioningRefresh: vi.fn((serverId: string, target?: string) =>
    Promise.resolve({
      server_id: serverId,
      operation: "deploy",
      preview_id: "0".repeat(64),
      saved_sha: target ?? "c-111222333",
      deployed_sha: "c-111222333",
      entries: [],
    }),
  ),
  listClassCSnapshots: vi.fn().mockResolvedValue([]),
  createClassCSnapshot: vi.fn(),
  restoreClassCSnapshot: vi.fn(),
  deleteClassCSnapshot: vi.fn(),
  listDynamicClassC: vi.fn().mockResolvedValue([]),
  resetDynamicClassC: vi.fn(),
  listSecrets: vi.fn().mockResolvedValue([]),
  extractSecret: vi.fn(),
  deleteSecret: vi.fn(),
  mergeServerCommits: vi.fn(),
  stopServer: vi.fn(),
  startServer: vi.fn(),
  restartServer: vi.fn(),
  listDataTemplates: vi.fn(),
  createDataTemplate: vi.fn(),
  deleteDataTemplate: vi.fn(),
  saveBranchDataTemplate: vi.fn(),
  allocateBranchPortSet: vi.fn(),
  setBranchPortSet: vi.fn(),
  getBranchRuntime: vi.fn(),
  startBranchRun: vi.fn(),
  stopBranchRun: vi.fn(),
  destroyBranchRun: vi.fn(),
  getBranchConsole: vi.fn(),
  sendBranchConsoleCommand: vi.fn(),
  getGitHubStatus: vi.fn(),
  generateGitHubDeployKey: vi.fn(),
  connectGitHub: vi.fn(),
  rotateGitHubCredentials: vi.fn(),
  disconnectGitHub: vi.fn(),
  fetchGitHubSync: vi.fn(),
  pushGitHubBranch: vi.fn(),
  listGitHubWebhookDeliveries: vi.fn(),
  redeliverGitHubWebhook: vi.fn(),
};

vi.mock("@/services/api", () => ({
  createApiClient: () => mockApi,
  createAuthenticatedApi: () => mockApi,
}));

const mockBranches = [
  {
    id: "b-main",
    server_id: "srv-vers-1",
    name: "main",
    head_commit_id: "c-111222333",
    created_at: "2026-09-14T10:00:00Z",
    status: "active",
    is_protected: true,
  },
  {
    id: "b-trial",
    server_id: "srv-vers-1",
    name: "feat-trial",
    head_commit_id: "c-444555666",
    created_at: "2026-09-14T11:00:00Z",
    status: "active",
    is_protected: false,
    runtime_status: "running",
    container_provisioned: true,
    active_commit_sha: "abcdef1234567890",
    port_set: {
      game_port: 25610,
      rcon_port: 25611,
      query_port: 25612,
      plugin_ports: {},
    },
    worktree_locked: true,
  },
  {
    id: "b-test",
    server_id: "srv-vers-1",
    name: "test",
    head_commit_id: "c-000111222",
    created_at: "2026-09-14T11:15:00Z",
    status: "active",
    is_protected: false,
    runtime_status: "stopped",
    container_provisioned: false,
    port_set: null,
    worktree_locked: false,
  },
  {
    id: "b-cleanup",
    server_id: "srv-vers-1",
    name: "feat-cleanup",
    head_commit_id: "c-777888999",
    created_at: "2026-09-14T11:30:00Z",
    status: "active",
    is_protected: false,
    runtime_status: "stopped",
    container_provisioned: false,
    port_set: null,
    worktree_locked: false,
  },
];

const mockCommits = [
  {
    id: "c-111222333",
    server_id: "srv-vers-1",
    branch_id: "b-main",
    parent_commit_id: "c-000111222",
    parent_commit_ids: ["c-000111222"],
    author_id: "admin",
    message: "Initial baseline configuration",
    manifest: {
      server_type: "ServerType.PURPUR",
      minecraft_version: "1.21.1",
      configs: {},
      mods: [],
      env_vars: {},
      java_args: "-Xmx4G",
    },
    world_snapshot_id: null,
    created_at: "2026-09-14T10:05:00Z",
  },
  {
    id: "c-000111222",
    server_id: "srv-vers-1",
    branch_id: "b-other-branch",
    parent_commit_id: null,
    parent_commit_ids: [],
    author_id: "123e4567-e89b-12d3-a456-426614174000",
    message: "Merged ancestor commit",
    manifest: {
      server_type: "purpur",
      minecraft_version: "1.21.1",
      configs: {},
      mods: [],
      env_vars: {},
      java_args: "",
    },
    world_snapshot_id: null,
    created_at: "2026-09-14T09:05:00Z",
  },
];

const mockVersioningSettings = {
  server_id: "srv-vers-1",
  previous_tree_retention: "until_confirm",
};

describe("ServerVersioningPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useToastStore.getState().clear();
    useOperationStore.getState().reset();
    mockAuthState.canViewVersioning = true;
    mockAuthState.canVersioning = true;
    mockApi.getServer.mockResolvedValue({
      server_id: "srv-vers-1",
      name: "Purpur Main",
      server_type: "purpur",
      minecraft_version: "1.21.1",
      mode: "advanced",
    });
    mockApi.getServerBranches.mockResolvedValue(mockBranches);
    mockApi.getServerCommits.mockResolvedValue(mockCommits);
    mockApi.getVersioningSettings.mockResolvedValue(mockVersioningSettings);
    mockApi.listDataTemplates.mockResolvedValue([]);
    mockApi.getBranchRuntime.mockResolvedValue(null);
    mockApi.diffCommits.mockResolvedValue({
      from_commit_id: "main",
      to_commit_id: "feat-trial",
      has_changes: true,
      configs: { added: ["config/new.yml"], modified: ["server.properties"], removed: [] },
      mods: { added: [], removed: [], modified: [] },
      env_vars: { added: {}, removed: {}, modified: {} },
      server_type: null,
      minecraft_version: null,
      java_args: null,
    });
    mockApi.getRefreshState.mockResolvedValue({
      server_id: "srv-vers-1",
      live_commit_sha: "c-111222333",
      active_journal: null,
      latest_journal: {
        journal_id: "j1",
        server_id: "srv-vers-1",
        phase: "COMPLETED",
        terminal: true,
        target_main_sha: "c-111222333",
        previous_main_sha: "c-000111222",
        class_c_snapshot_id: "snap1",
        previous_dir: "/tmp/prev",
        retention_policy: "until_confirm",
        retain_until: null,
        rollback_reason: null,
        error_detail: null,
        created_at: "2026-09-14T10:00:00Z",
        updated_at: "2026-09-14T10:01:00Z",
      },
      can_confirm_upgrade: true,
      can_rollback: true,
      previous_tree_retention: "until_confirm",
    });
    mockApi.refreshServer.mockResolvedValue({
      server_id: "srv-vers-1",
      journal_id: "j2",
      phase: "COMPLETED",
      status: "ok",
    });
    mockApi.rollbackRefresh.mockResolvedValue({
      server_id: "srv-vers-1",
      journal_id: "j1",
      phase: "ROLLED_BACK",
      status: "ok",
    });
    mockApi.confirmUpgrade.mockResolvedValue({
      server_id: "srv-vers-1",
      journal_id: "j1",
      phase: "UPGRADE_CONFIRMED",
      status: "ok",
    });
    mockApi.releaseRefreshPins.mockResolvedValue({
      server_id: "srv-vers-1",
      journal_id: "j1",
      phase: "ROLLED_BACK",
      status: "ok",
    });
    mockApi.deleteServerBranch.mockResolvedValue({ deleted: true });
    mockApi.stopServer.mockResolvedValue({ status: "stopped" });
    mockApi.startServer.mockResolvedValue({ status: "running" });
    mockApi.restartServer.mockResolvedValue({ status: "running" });
    mockApi.mergeServerCommits.mockResolvedValue({
      commit_id: "m1",
      server_id: "srv-vers-1",
      branch_name: "main",
      parent_commit_ids: ["c-111222333", "c-444555666"],
      warnings: [],
    });
    mockApi.getBranchConsole.mockResolvedValue({
      server_id: "srv-vers-1",
      branch_name: "feat-trial",
      runtime_id: "rt-1",
      container_name: "onx-feat-trial",
      lines: ["[INFO] Branch container ready"],
    });
    mockApi.listClassCSnapshots.mockResolvedValue([
      {
        snapshot_id: "snap1",
        server_id: "srv-vers-1",
        created_at: "2026-09-14T10:00:00Z",
        manifest_sha256: "abcd1234",
        pinned: false,
        entry_count: 1,
        archive_size_bytes: 2048,
      },
    ]);
    mockApi.listDynamicClassC.mockResolvedValue([
      {
        server_id: "srv-vers-1",
        relpath: "whitelist.json",
        promoted_at: "2026-09-14T10:00:00Z",
        main_commit_sha: "c-111222333",
      },
    ]);
    mockApi.listSecrets.mockResolvedValue([
      {
        server_id: "srv-vers-1",
        key_name: "DB_PASSWORD",
        placeholder: "${ONX_SECRET_DB_PASSWORD}",
        kek_version: 1,
        created_at: "2026-09-14T10:00:00Z",
        updated_at: "2026-09-14T10:00:00Z",
      },
    ]);
    mockApi.extractSecret.mockResolvedValue({
      server_id: "srv-vers-1",
      branch: "feat-trial",
      path: "config.yml",
      key_name: "DB_PASSWORD",
      placeholder: "${ONX_SECRET_DB_PASSWORD}",
      replaced_occurrences: 1,
      remaining_findings: [],
    });
  });

  const renderPage = (
    initialUrl = "/servers/srv-vers-1/versioning",
    options?: { serverMode?: ServerMode; initialBranch?: string },
  ) => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const setBranch = vi.fn();
    return render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[initialUrl]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
              branch: options?.initialBranch ?? "main",
              setBranch,
              gitBacked: true,
              serverMode: options?.serverMode ?? "advanced",
            }}
          >
            <Routes>
              <Route
                path="/servers/:serverId/versioning"
                element={<ServerVersioningPage />}
              />
              <Route
                path="/servers/:serverId/settings"
                element={<div data-testid="settings-route">Settings</div>}
              />
              <Route
                path="/servers/:serverId/files"
                element={<div data-testid="files-route">Files</div>}
              />
              <Route
                path="/servers/:serverId/console"
                element={<div data-testid="console-route">Console</div>}
              />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  };

  it("renders the clean 3-tab cockpit with branches & sandboxes visible immediately on landing", async () => {
    renderPage();

    expect(await screen.findByTestId("production-branch-card")).toBeInTheDocument();
    expect(screen.getByText("Git & Versioning")).toBeInTheDocument();
    expect(screen.getByTestId("branch-card-feat-trial")).toBeInTheDocument();
    expect(screen.getByText("Game: 25610")).toBeInTheDocument();
    expect(screen.getByText("RCON: 25611")).toBeInTheDocument();
    expect(screen.queryByText(/3-Step Safe Testing/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Uncommitted Live Server Changes/i)).not.toBeInTheDocument();
  });

  it("enforces Simple Mode guard and fires zero versioning API calls", async () => {
    renderPage("/servers/srv-vers-1/versioning", { serverMode: "simple" });

    expect(
      await screen.findByTestId("versioning-simple-mode-guard"),
    ).toBeInTheDocument();
    expect(mockApi.getServerBranches).not.toHaveBeenCalled();
    expect(mockApi.getServerCommits).not.toHaveBeenCalled();
    expect(mockApi.getRefreshState).not.toHaveBeenCalled();
  });

  it("enforces RBAC v2 read-only mode when canVersioning is false", async () => {
    mockAuthState.canVersioning = false;
    renderPage();

    expect(
      await screen.findByTestId("versioning-readonly-badge"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New Branch" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Apply" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Merge to main" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Data Templates" })).not.toBeInTheDocument();
  });

  it("restarts directly to sync pending main and supports Undo Last Deploy", async () => {
    const user = userEvent.setup();
    mockApi.getServer.mockResolvedValue({
      server_id: "srv-vers-1",
      name: "Purpur Main",
      server_type: "purpur",
      minecraft_version: "1.21.1",
      mode: "advanced",
      status: "RUNNING",
    });
    mockApi.getRefreshState.mockResolvedValue({
      server_id: "srv-vers-1",
      live_commit_sha: "c-000111222",
      main_sync_state: "sync",
      active_journal: null,
      latest_journal: {
        journal_id: "j1",
        server_id: "srv-vers-1",
        phase: "COMPLETED",
        terminal: true,
        target_main_sha: "c-000111222",
        previous_main_sha: "c-999000111",
        class_c_snapshot_id: "snap0",
        previous_dir: "/tmp/prev0",
        retention_policy: "until_confirm",
        retain_until: null,
        rollback_reason: null,
        error_detail: null,
        created_at: "2026-09-14T09:00:00Z",
        updated_at: "2026-09-14T09:01:00Z",
      },
      can_confirm_upgrade: true,
      can_rollback: true,
      previous_tree_retention: "until_confirm",
    });
    renderPage();

    await user.click(await screen.findByRole("button", { name: "Restart" }));
    await waitFor(() => {
      expect(mockApi.restartServer).toHaveBeenCalledWith("srv-vers-1");
    });
    expect(mockApi.refreshServer).not.toHaveBeenCalled();
    expect(mockApi.stopServer).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Undo Last Deploy" }));
    const undoDialog = await screen.findByRole("dialog", {
      name: "Undo Last Live Deployment?",
    });
    const undoHgCheckbox = within(undoDialog).getByLabelText(
      /Boot check/i,
    );
    expect(undoHgCheckbox).not.toBeChecked();
    await user.click(within(undoDialog).getByRole("button", { name: "Undo Last Deploy" }));
    await waitFor(() => {
      expect(mockApi.rollbackRefresh).toHaveBeenCalledWith("srv-vers-1", {
        journal_id: "j1",
        reason: "operator_requested",
        background: true,
        run_health_gate: false,
      });
    });
  });

  it("sends run_health_gate: true for Undo Last Deploy only when the operator opts in", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: "Undo Last Deploy" }));
    const undoDialog = await screen.findByRole("dialog", {
      name: "Undo Last Live Deployment?",
    });
    const undoHgCheckbox = within(undoDialog).getByLabelText(
      /Boot check/i,
    );
    await user.click(undoHgCheckbox);
    expect(undoHgCheckbox).toBeChecked();
    await user.click(within(undoDialog).getByRole("button", { name: "Undo Last Deploy" }));

    await waitFor(() => {
      expect(mockApi.rollbackRefresh).toHaveBeenCalledWith("srv-vers-1", {
        journal_id: "j1",
        reason: "operator_requested",
        background: true,
        run_health_gate: true,
      });
    });
  });

  it("shows all commits on a non-main 'test' branch and restores cleanly without a preview", async () => {
    const user = userEvent.setup();
    renderPage("/servers/srv-vers-1/versioning?tab=snapshots", {
      initialBranch: "test",
    });

    expect(await screen.findByText("Initial baseline configuration")).toBeInTheDocument();
    expect(screen.getByText("Merged ancestor commit")).toBeInTheDocument();
    // Snapshots tab commit action is labelled "Commit changes", not "Save Snapshot".
    expect(
      screen.getByRole("button", { name: "Commit changes" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Save Snapshot/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/ServerType\.PURPUR/)).not.toBeInTheDocument();
    expect(screen.getAllByText("Purpur 1.21.1").length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText(/123e4567-e89b/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Inspect Manifest" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Merged ancestor commit" }));
    await user.click(screen.getByRole("button", { name: "Restore" }));
    const restoreDialog = await screen.findByRole("dialog", {
      name: "Restore Snapshot to Live Server",
    });
    expect(within(restoreDialog).queryByLabelText(/Boot check/i)).not.toBeInTheDocument();
    const startBox = within(restoreDialog).getByLabelText("Start");
    expect(startBox).not.toBeChecked();
    const restoreBtn = within(restoreDialog).getByRole("button", { name: "Restore" });
    await waitFor(() => expect(restoreBtn).not.toBeDisabled());
    await user.click(restoreBtn);

    await waitFor(() => {
      expect(mockApi.refreshServer).toHaveBeenCalledWith("srv-vers-1", {
        target_main_sha: "c-000111222",
        apply_to_live: false,
      });
    });
    expect(mockApi.restartServer).not.toHaveBeenCalled();
    expect(mockApi.startServer).not.toHaveBeenCalled();
    expect(screen.queryByTestId("console-route")).not.toBeInTheDocument();
  });

  it("replaces Test in Sandbox with Branch Here and submits from_commit", async () => {
    const user = userEvent.setup();
    renderPage("/servers/srv-vers-1/versioning?tab=snapshots", {
      initialBranch: "feat-trial",
    });

    await user.click(await screen.findByRole("button", { name: "Initial baseline configuration" }));
    const createBranchBtns = await screen.findAllByRole("button", {
      name: "Branch Here",
    });
    expect(createBranchBtns.length).toBeGreaterThan(0);
    expect(
      screen.queryByRole("button", { name: "Test in Sandbox" }),
    ).not.toBeInTheDocument();

    await user.click(createBranchBtns[0]);
    const dialog = await screen.findByRole("dialog", { name: "Create New Branch" });
    const sourceChip = within(dialog).getByTestId("create-branch-source-commit");
    expect(sourceChip).toHaveTextContent("Starting from commit");
    expect(sourceChip).toHaveTextContent("c-111222");

    mockApi.createServerBranch.mockResolvedValueOnce({
      success: true,
      name: "hotfix-from-commit",
    });
    const input = within(dialog).getByLabelText("Branch Name");
    await user.type(input, "hotfix-from-commit");
    await user.click(within(dialog).getByRole("button", { name: "Create Branch" }));

    await waitFor(() => {
      expect(mockApi.createServerBranch).toHaveBeenCalledWith("srv-vers-1", {
        name: "hotfix-from-commit",
        from_commit: "c-111222333",
      });
    });
  });

  it("previews merge diff, renders structured conflicts, and prompts to deploy after merge", async () => {
    const user = userEvent.setup();
    renderPage();

    const mergeBtns = await screen.findAllByRole("button", { name: "Merge to main" });
    await user.click(mergeBtns[0]);
    const dialog = await screen.findByRole("dialog", { name: "Merge Branch" });

    await waitFor(() => {
      expect(mockApi.diffCommits).toHaveBeenCalledWith("srv-vers-1", "main", "feat-trial");
    });
    expect(within(dialog).getByText(/config files changed/i)).toBeInTheDocument();

    // First attempt: conflict + finding
    mockApi.mergeServerCommits.mockRejectedValueOnce(
      Object.assign(new Error("Merge conflict"), {
        detail: {
          conflicts: [{ path: "server.properties", key_path: "motd", base: "b", ours: "o", theirs: "t" }],
          findings: [{ path: "config.yml", pattern: "api_key", message: "Exposed secret" }],
        },
      }),
    );
    await user.click(within(dialog).getByRole("button", { name: "Merge Branch" }));

    expect(await within(dialog).findByText(/Merge Conflicts Detected/i)).toBeInTheDocument();
    expect(within(dialog).getByText(/Secret Scan Blocked Merge/i)).toBeInTheDocument();

    // Second attempt: success -> Done only (stopped server syncs on Start)
    await user.click(within(dialog).getByRole("button", { name: "Merge Branch" }));
    expect(
      await within(dialog).findByRole("button", { name: "Done" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Apply" })).not.toBeInTheDocument();
  });

  it("refreshes server list and detail queries after a successful merge", async () => {
    const invalidateSpy = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    try {
      const user = userEvent.setup();
      renderPage();

      const mergeBtns = await screen.findAllByRole("button", { name: "Merge to main" });
      await user.click(mergeBtns[0]);
      const dialog = await screen.findByRole("dialog", { name: "Merge Branch" });
      invalidateSpy.mockClear();

      await user.click(within(dialog).getByRole("button", { name: "Merge Branch" }));
      expect(
        await within(dialog).findByRole("button", { name: "Done" }),
      ).toBeInTheDocument();

      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["servers"] });
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ["servers", "detail", "srv-vers-1"],
        });
      });
    } finally {
      invalidateSpy.mockRestore();
    }
  });

  it("Restart after merge calls restartServer directly with no stop or deploy modal", async () => {
    const user = userEvent.setup();
    mockApi.getServer.mockResolvedValue({
      server_id: "srv-vers-1",
      name: "Purpur Main",
      server_type: "purpur",
      minecraft_version: "1.21.1",
      mode: "advanced",
      status: "RUNNING",
    });
    mockApi.mergeServerCommits.mockResolvedValue({
      commit_id: "m1",
      server_id: "srv-vers-1",
      branch_name: "main",
      parent_commit_ids: ["c-111222333", "c-444555666"],
      warnings: [],
      live_sync: "pending",
      live_sync_reason: "Server is running; stop it before applying merged changes.",
    });
    renderPage();

    const mergeBtns = await screen.findAllByRole("button", { name: "Merge to main" });
    await user.click(mergeBtns[0]);
    const dialog = await screen.findByRole("dialog", { name: "Merge Branch" });
    await user.click(within(dialog).getByRole("button", { name: "Merge Branch" }));
    await user.click(
      await within(dialog).findByRole("button", { name: "Restart" }),
    );

    await waitFor(() => {
      expect(mockApi.restartServer).toHaveBeenCalledWith("srv-vers-1");
    });
    expect(mockApi.stopServer).not.toHaveBeenCalled();
    expect(mockApi.refreshServer).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("dialog", { name: "Sync main to Live Server" }),
    ).not.toBeInTheDocument();
  });

  it("supports Delete Branch from branch overflow menu while blocking active sandboxes", async () => {
    const user = userEvent.setup();
    renderPage();

    // Running sandbox branch disables Delete Branch
    await user.click(
      await screen.findByRole("button", { name: "More actions for feat-trial" }),
    );
    expect(screen.getByRole("button", { name: "Delete Branch" })).toBeDisabled();

    // Stopped branch allows Delete Branch
    await user.click(
      screen.getByRole("button", { name: "More actions for feat-cleanup" }),
    );
    await user.click(screen.getByRole("button", { name: "Delete Branch" }));

    const confirmDialog = await screen.findByRole("dialog", {
      name: 'Delete branch "feat-cleanup"?',
    });
    await user.click(within(confirmDialog).getByRole("button", { name: "Delete Branch" }));

    await waitFor(() => {
      expect(mockApi.deleteServerBranch).toHaveBeenCalledWith(
        "srv-vers-1",
        "feat-cleanup",
      );
    });
  });

  it("saves Keep Previous Server Files from Snapshots & Rollback", async () => {
    const user = userEvent.setup();
    mockApi.updateVersioningSettings.mockResolvedValue({
      ...mockVersioningSettings,
      previous_tree_retention: "24h",
    });

    renderPage("/servers/srv-vers-1/versioning?tab=snapshots");
    expect(await screen.findByText("Keep Previous Server Files")).toBeInTheDocument();

    await user.click(screen.getByLabelText(/Keep for 24 hours/i));
    await user.click(screen.getByRole("button", { name: "Save Policy" }));

    await waitFor(() => {
      expect(mockApi.updateVersioningSettings).toHaveBeenCalledWith("srv-vers-1", {
        previous_tree_retention: "24h",
      });
    });
  });

  it("validates branch names client-side in CreateBranchModal", async () => {
    const user = userEvent.setup();
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "New Branch" }));
    const input = screen.getByLabelText("Branch Name");
    await user.type(input, "bad branch name");
    expect(
      screen.getByText(/Use 1–63 characters/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create Branch" })).toBeDisabled();

    await user.clear(input);
    await user.type(input, "feat-valid-1");
    mockApi.createServerBranch.mockResolvedValueOnce({ success: true });
    await user.click(screen.getByRole("button", { name: "Create Branch" }));

    await waitFor(() => {
      expect(mockApi.createServerBranch).toHaveBeenCalledWith("srv-vers-1", {
        name: "feat-valid-1",
      });
    });
  });

  it("switches active context back to main and refreshes branches when deleting the active branch", async () => {
    const user = userEvent.setup();
    let currentBranches = [
      {
        id: "b-alpha",
        server_id: "srv-vers-1",
        name: "add_modback",
        head_commit_id: "abc12345",
        created_at: "2026-04-01T00:00:00Z",
        status: "active",
        is_protected: false,
        protection_policy: null,
        runtime_status: "stopped",
        container_provisioned: false,
      },
      {
        id: "b-main",
        server_id: "srv-vers-1",
        name: "main",
        head_commit_id: "abc12345",
        created_at: "2026-04-01T00:00:00Z",
        status: "active",
        is_protected: true,
        protection_policy: {
          require_test_pass: false,
          allow_direct_commit: true,
          allow_force_bypass: true,
          prevent_deletion: true,
        },
        runtime_status: "stopped",
        container_provisioned: false,
      },
      {
        id: "b-mp",
        server_id: "srv-vers-1",
        name: "modpack-install-17447c87",
        head_commit_id: "abc12345",
        created_at: "2026-04-01T00:00:00Z",
        status: "active",
        is_protected: false,
        protection_policy: null,
        runtime_status: "stopped",
        container_provisioned: false,
      },
    ];
    mockApi.getServerBranches.mockImplementation(() =>
      Promise.resolve([...currentBranches]),
    );
    mockApi.deleteServerBranch.mockImplementation(
      async (_sid: string, name: string) => {
        currentBranches = currentBranches.filter((b) => b.name !== name);
        return { status: "deleted", name };
      },
    );

    mockApi.getLiveChanges.mockResolvedValue({
      has_changes: true,
      configs: { added: [], modified: ["onx-jars.lock.json"], removed: [] },
      mods: { added: [], modified: [], removed: [] },
      env_vars: { added: {}, modified: {}, removed: {} },
      server_type: null,
      minecraft_version: null,
      java_args: null,
    });

    const setBranchSpy = vi.fn();
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-vers-1/versioning?branch=modpack-install-17447c87"]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
              branch: "modpack-install-17447c87",
              setBranch: setBranchSpy,
              gitBacked: true,
              serverMode: "advanced",
            }}
          >
            <Routes>
              <Route
                path="/servers/:serverId/versioning"
                element={<ServerVersioningPage />}
              />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(
      await screen.findByRole("button", {
        name: /Commit changes \(modpack-install-17447c87\)/i,
      }),
    ).toBeInTheDocument();

    await user.click(
      await screen.findByRole("button", {
        name: "More actions for modpack-install-17447c87",
      }),
    );
    await user.click(screen.getByRole("button", { name: "Delete Branch" }));
    const confirmDialog = await screen.findByRole("dialog", {
      name: 'Delete branch "modpack-install-17447c87"?',
    });
    await user.click(
      within(confirmDialog).getByRole("button", { name: "Delete Branch" }),
    );

    await waitFor(() => {
      expect(mockApi.deleteServerBranch).toHaveBeenCalledWith(
        "srv-vers-1",
        "modpack-install-17447c87",
      );
    });
    // Context switches back to main (NOT add_modback, and NOT stuck on modpack-install-17447c87)
    await waitFor(() => {
      expect(setBranchSpy).toHaveBeenCalledWith("main");
    });
    await waitFor(() => {
      expect(
        screen.queryByRole("button", {
          name: /Commit changes \(modpack-install-17447c87\)/i,
        }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: /Commit changes \(add_modback\)/i,
        }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: "More actions for modpack-install-17447c87",
        }),
      ).not.toBeInTheDocument();
    });
  });

  it("never paints the green LIVE badge on a ROLLED_BACK journal and uses live_commit_sha", async () => {
    mockApi.getRefreshState.mockResolvedValue({
      server_id: "srv-vers-1",
      active_journal: null,
      latest_journal: {
        journal_id: "j-rb",
        server_id: "srv-vers-1",
        phase: "ROLLED_BACK",
        terminal: true,
        target_main_sha: "c-111222333",
        previous_main_sha: "c-000111222",
        class_c_snapshot_id: "snap1",
        previous_dir: "/tmp/prev",
        retention_policy: "until_confirm",
        retain_until: null,
        rollback_reason: "server did not report ready within 120s",
        error_detail: "server did not report ready within 120s",
        created_at: "2026-09-14T10:00:00Z",
        updated_at: "2026-09-14T10:02:00Z",
      },
      live_commit_sha: "c-000111222",
      can_confirm_upgrade: false,
      can_rollback: false,
      previous_tree_retention: "until_confirm",
    });

    renderPage("/servers/srv-vers-1/versioning?tab=snapshots");

    expect(await screen.findByText("Initial baseline configuration")).toBeInTheDocument();
    expect(screen.queryByTestId("commit-live-badge-c-111222333")).not.toBeInTheDocument();
    expect(screen.getByTestId("commit-live-badge-c-000111222")).toBeInTheDocument();
  });

  it("expands changes inline and keeps the live revision consistent on main", async () => {
    const user = userEvent.setup();
    renderPage("/servers/srv-vers-1/versioning");
    const pill = await screen.findByTestId("live-deployment-pill");
    expect(pill).toHaveTextContent("Live: c-111222");
    expect(screen.getByTestId("production-branch-card")).toHaveTextContent("Live: c-111222");
    await user.click(screen.getByRole("tab", { name: /Snapshots & Rollback/i }));
    const snapshot = await screen.findByRole("button", { name: "Merged ancestor commit" });
    expect(mockApi.diffCommits).not.toHaveBeenCalled();
    await user.click(snapshot);
    expect(snapshot).toHaveAttribute("aria-expanded", "true");
    await waitFor(() =>
      expect(mockApi.diffCommits).toHaveBeenCalledWith("srv-vers-1", "c-000111222", "c-111222333")
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Branch Here" })).toBeVisible();
    await user.click(snapshot);
    expect(snapshot).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: "Branch Here" })).not.toBeInTheDocument();
  });

  it("shows the restore error in the modal and never a success message", async () => {
    const user = userEvent.setup();
    mockApi.refreshServer.mockRejectedValueOnce(
      new Error("server did not report ready within 300s"),
    );

    renderPage("/servers/srv-vers-1/versioning?tab=snapshots");
    expect(await screen.findByText("Merged ancestor commit")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Merged ancestor commit" }));
    await user.click(screen.getByRole("button", { name: "Restore" }));
    const restoreDialog = await screen.findByRole("dialog", {
      name: "Restore Snapshot to Live Server",
    });
    const restoreBtn = within(restoreDialog).getByRole("button", { name: "Restore" });
    await waitFor(() => expect(restoreBtn).not.toBeDisabled());
    await user.click(restoreBtn);

    expect(
      await within(restoreDialog).findByText(/server did not report ready within 300s/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Restored snapshot/i)).not.toBeInTheDocument();
  });

  it("restore with Restart checked forwards to main then restarts, opening conflicts on conflict", async () => {
    const user = userEvent.setup();
    mockApi.getServer.mockResolvedValue({
      server_id: "srv-vers-1",
      name: "Purpur Main",
      server_type: "purpur",
      minecraft_version: "1.21.1",
      mode: "advanced",
      status: "RUNNING",
    });
    mockApi.restartServer.mockRejectedValueOnce(
      Object.assign(new Error("Live files conflict with main."), {
        code: "LIVE_SYNC_CONFLICT",
      }),
    );

    renderPage("/servers/srv-vers-1/versioning?tab=snapshots", {
      initialBranch: "feat-trial",
    });

    expect(await screen.findByText("Merged ancestor commit")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Merged ancestor commit" }));
    await user.click(screen.getByRole("button", { name: "Restore" }));
    const restoreDialog = await screen.findByRole("dialog", {
      name: "Restore Snapshot to Live Server",
    });
    const restartBox = within(restoreDialog).getByLabelText("Restart");
    expect(restartBox).not.toBeChecked();
    await user.click(restartBox);
    const restoreBtn = within(restoreDialog).getByRole("button", { name: "Restore" });
    await waitFor(() => expect(restoreBtn).not.toBeDisabled());
    await user.click(restoreBtn);

    await waitFor(() => {
      expect(mockApi.refreshServer).toHaveBeenCalledWith("srv-vers-1", {
        target_main_sha: "c-000111222",
        apply_to_live: false,
      });
    });
    await waitFor(() => {
      expect(mockApi.restartServer).toHaveBeenCalledWith("srv-vers-1");
    });
    expect(
      await screen.findByRole("dialog", { name: "Resolve conflicts" }),
    ).toBeInTheDocument();
  });

  it("restore with Start checked forwards to main then starts", async () => {
    const user = userEvent.setup();
    renderPage("/servers/srv-vers-1/versioning?tab=snapshots", {
      initialBranch: "feat-trial",
    });

    expect(await screen.findByText("Merged ancestor commit")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Merged ancestor commit" }));
    await user.click(screen.getByRole("button", { name: "Restore" }));
    const restoreDialog = await screen.findByRole("dialog", {
      name: "Restore Snapshot to Live Server",
    });
    await user.click(within(restoreDialog).getByLabelText("Start"));
    const restoreBtn = within(restoreDialog).getByRole("button", { name: "Restore" });
    await waitFor(() => expect(restoreBtn).not.toBeDisabled());
    await user.click(restoreBtn);

    await waitFor(() => {
      expect(mockApi.refreshServer).toHaveBeenCalledWith("srv-vers-1", {
        target_main_sha: "c-000111222",
        apply_to_live: false,
      });
      expect(mockApi.startServer).toHaveBeenCalledWith("srv-vers-1");
    });
  });

  it("shows the Protected pill only when main is really protected and Up to date when synced", async () => {
    renderPage();
    const card = await screen.findByTestId("production-branch-card");
    expect(card).toHaveTextContent("Protected");
    expect(
      screen.getByRole("button", { name: "Up to date" }),
    ).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Apply" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Manage All Branches/i }),
    ).not.toBeInTheDocument();
  });

  it("shows Syncs on Start and a single New Branch control when stopped with pending main", async () => {
    mockApi.getRefreshState.mockResolvedValue({
      server_id: "srv-vers-1",
      live_commit_sha: "c-000111222",
      main_sync_state: "sync",
      active_journal: null,
      latest_journal: null,
      can_confirm_upgrade: false,
      can_rollback: false,
      previous_tree_retention: "until_confirm",
    });
    renderPage();
    const card = await screen.findByTestId("production-branch-card");
    expect(await within(card).findByTestId("main-syncs-on-start")).toHaveTextContent(
      "Syncs on Start",
    );
    expect(within(card).queryByRole("button", { name: "Restart" })).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "New Branch" })).toHaveLength(1);
  });

  it("shows Diverged in the main card when live diverged from main", async () => {
    mockApi.getRefreshState.mockResolvedValue({
      server_id: "srv-vers-1",
      live_commit_sha: "c-000111222",
      main_sync_state: "diverged",
      active_journal: null,
      latest_journal: null,
      can_confirm_upgrade: false,
      can_rollback: false,
      previous_tree_retention: "until_confirm",
    });
    renderPage();
    const card = await screen.findByTestId("production-branch-card");
    expect(card).toHaveTextContent("Diverged");
    expect(card).toHaveTextContent("Live diverged from main");
  });

  it("hides the Protected pill and offers Commit changes (main) on unprotected main", async () => {
    mockApi.getServerBranches.mockResolvedValue(
      mockBranches.map((b) =>
        b.name === "main" ? { ...b, is_protected: false } : b,
      ),
    );
    renderPage();
    const card = await screen.findByTestId("production-branch-card");
    expect(card).not.toHaveTextContent("Protected");
    expect(
      await screen.findByRole("button", { name: "Commit changes (main)" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Save Snapshot/i }),
    ).not.toBeInTheDocument();
  });

  it("defaults to health checks and reports a failed policy save", async () => {
    const user = userEvent.setup();
    mockApi.getVersioningSettings.mockResolvedValue({});
    mockApi.updateVersioningSettings.mockRejectedValueOnce(new Error("Save failed"));
    renderPage("/servers/srv-vers-1/versioning?tab=snapshots");
    expect(await screen.findByLabelText(/Delete immediately after health checks/)).toBeChecked();
    await user.click(screen.getByLabelText(/Keep for 72 hours/));
    await user.click(screen.getByRole("button", { name: "Save Policy" }));
    await waitFor(() => expect(useToastStore.getState().toasts.at(-1)).toMatchObject({
      type: "error", title: "Could not save the retention policy.",
    }));
    expect(screen.getByLabelText(/Keep for 72 hours/)).toBeChecked();
  });

  it("opens Data Templates from Branches & Sandboxes", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Data Templates" }));
    expect(await screen.findByRole("dialog", { name: "Data Templates" })).toBeInTheDocument();
  });

  it("keeps both branch cards and all tabs free of GitHub UI and requests", async () => {
    const user = userEvent.setup();
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    try {
      renderPage();
      expect(await screen.findByTestId("branch-card-feat-trial")).toBeInTheDocument();
      expect(screen.getByTestId("production-branch-card")).toBeInTheDocument();
      expect(screen.queryByText(/github/i)).not.toBeInTheDocument();
      await user.click(screen.getByRole("tab", { name: "Snapshots & Rollback" }));
      expect(screen.queryByText(/github/i)).not.toBeInTheDocument();
      await user.click(screen.getByRole("tab", { name: "Vault" }));
      expect(await screen.findByText("DB_PASSWORD")).toBeInTheDocument();
      expect(screen.queryByText(/github/i)).not.toBeInTheDocument();
      for (const [name, method] of Object.entries(mockApi)) {
        if (/github/i.test(name)) expect(method).not.toHaveBeenCalled();
      }
      for (const [input] of fetchSpy.mock.calls) {
        expect(input instanceof Request ? input.url : String(input)).not.toContain("/github");
      }
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it.each(["openVault=true", "tab=vault", "tab=sync"])("opens Secrets directly for %s", async (params) => {
    mockApi.listDynamicClassC.mockResolvedValue([]);
    renderPage(`/servers/srv-vers-1/versioning?${params}`);
    expect(await screen.findByText("${ONX_SECRET_DB_PASSWORD}")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Vault" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "Secrets" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Live Data Snapshots" })).toBeInTheDocument();
    expect(screen.queryByText("Live-only Files")).not.toBeInTheDocument();
    expect(screen.queryByText("Keep Previous Server Files")).not.toBeInTheDocument();
    expect(screen.queryByText(/Data Templates/)).not.toBeInTheDocument();
    expect(mockApi.listClassCSnapshots).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Branches & Sandboxes" }));
    expect(await screen.findByTestId("branch-cockpit-tab")).toBeInTheDocument();
  });

  it.each(["replaced_occurrences", "replacements_count", "replaced_count"])("allows main alone and warns on zero %s", async (field) => {
    const user = userEvent.setup();
    mockApi.getServerBranches.mockResolvedValue([{ ...mockBranches[0], is_protected: false }]);
    mockApi.extractSecret.mockResolvedValueOnce({ [field]: 0 });
    renderPage("/servers/srv-vers-1/versioning?tab=vault");
    expect(screen.queryByLabelText("Secret target branch")).not.toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Extract Secret" }));
    await user.selectOptions(screen.getByLabelText("Secret target branch"), "main");
    await user.type(screen.getByLabelText("Config file path"), "config.yml");
    await user.type(screen.getByLabelText("Secret key name"), "TEST");
    await user.type(screen.getByLabelText("Secret value"), "sample");
    await user.click(screen.getByRole("button", { name: "Extract" }));
    expect(mockApi.extractSecret).toHaveBeenCalledWith("srv-vers-1", expect.objectContaining({ branch: "main" }));
    expect(useToastStore.getState().toasts.at(-1)).toMatchObject({ type: "warning", title: "No occurrences replaced" });
    expect(screen.getByLabelText("Secret value")).toHaveValue("");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Secret target branch")).not.toBeInTheDocument();
  });

  it("excludes protected main and confirms the placeholder impact before deleting a secret", async () => {
    const user = userEvent.setup();
    renderPage("/servers/srv-vers-1/versioning?tab=vault");
    await user.click(await screen.findByRole("button", { name: "Extract Secret" }));
    expect(await screen.findByRole("option", { name: "test" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "main" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(/placeholder .* will no longer resolve/);
    expect(mockApi.deleteSecret).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Delete Secret" }));
    expect(mockApi.deleteSecret).toHaveBeenCalledWith("srv-vers-1", "DB_PASSWORD");
  });

  it.each([false, true])("reports the actual result when resuming Git tracking (reset: %s)", async (reset) => {
    const user = userEvent.setup();
    mockApi.resetDynamicClassC.mockResolvedValueOnce({ reset });
    renderPage("/servers/srv-vers-1/versioning?tab=vault");
    await user.click(await screen.findByRole("button", { name: "Live-only Files" }));
    await user.click(screen.getByRole("button", { name: "Resume Git tracking" }));
    const dialog = await screen.findByRole("dialog", { name: "Resume Git tracking" });
    expect(dialog).toHaveTextContent(/future deploys track this file in Git/);
    expect(dialog).toHaveTextContent(/does not change the live file now/);
    expect(mockApi.resetDynamicClassC).not.toHaveBeenCalled();
    mockApi.listDynamicClassC.mockResolvedValue([]);
    await user.click(within(dialog).getByRole("button", { name: "Resume Git tracking" }));
    expect(mockApi.resetDynamicClassC).toHaveBeenCalledWith("srv-vers-1", "whitelist.json");
    await waitFor(() => expect(screen.queryByText("Live-only Files")).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Secrets" })).toHaveAttribute("aria-pressed", "true");
    expect(useToastStore.getState().toasts.at(-1)?.type).toBe(reset ? "success" : "warning");
  });

  it("retries failed snapshot loads without presenting the list as empty", async () => {
    const user = userEvent.setup();
    mockApi.listClassCSnapshots.mockRejectedValueOnce(new Error("Forbidden"));
    renderPage("/servers/srv-vers-1/versioning?tab=vault");
    await user.click(await screen.findByRole("button", { name: "Live Data Snapshots" }));
    expect(await screen.findByText(/Could not load live data snapshots/)).toBeInTheDocument();
    expect(screen.queryByText(/No live data snapshots/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("snap1")).toBeInTheDocument();
    expect(screen.queryByText(/Could not load/)).not.toBeInTheDocument();
  });

  it("creates pinned snapshots and confirms restore and deletion", async () => {
    const user = userEvent.setup();
    renderPage("/servers/srv-vers-1/versioning?tab=vault");
    await user.click(await screen.findByRole("button", { name: "Live Data Snapshots" }));
    expect(await screen.findByText(/2\.0 KB/)).toBeInTheDocument();
    await user.click(screen.getByLabelText("Pin snapshot"));
    await user.click(screen.getByRole("button", { name: "Create Snapshot" }));
    expect(mockApi.createClassCSnapshot).toHaveBeenCalledWith("srv-vers-1", { pinned: true });
    for (const [action, method] of [["Restore", mockApi.restoreClassCSnapshot], ["Delete", mockApi.deleteClassCSnapshot]] as const) {
      await user.click(screen.getByRole("button", { name: action }));
      expect(method).not.toHaveBeenCalled();
      const dialog = await screen.findByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: `${action} Snapshot` }));
      expect(method).toHaveBeenCalledWith("srv-vers-1", "snap1");
    }
  });

  it("unpins a pinned vault snapshot via unpinOnly", async () => {
    const user = userEvent.setup();
    mockApi.listClassCSnapshots.mockResolvedValue([
      {
        snapshot_id: "snap-pinned-1",
        server_id: "srv-vers-1",
        created_at: "2026-09-14T10:00:00Z",
        manifest_sha256: "abcd1234",
        pinned: true,
        entry_count: 1,
        archive_size_bytes: 2048,
      },
    ]);
    mockApi.deleteClassCSnapshot.mockResolvedValue({
      status: "ok",
      server_id: "srv-vers-1",
      snapshot_id: "snap-pinned-1",
    });
    renderPage("/servers/srv-vers-1/versioning?tab=sync");
    await user.click(await screen.findByRole("button", { name: "Live Data Snapshots" }));
    const unpin = await screen.findByRole("button", { name: "Unpin" });
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    await user.click(unpin);
    await waitFor(() => {
      expect(mockApi.deleteClassCSnapshot).toHaveBeenCalledWith(
        "srv-vers-1",
        "snap-pinned-1",
        { unpinOnly: true },
      );
    });
  });
});
