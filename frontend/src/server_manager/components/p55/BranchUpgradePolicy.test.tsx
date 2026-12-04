import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import type {
  CompatibilityMatrixPayload,
  ServerUpgradeResponse,
} from "@/server_manager/types";
import { SafeUpgradeWizardModal } from "./SafeUpgradeWizardModal";
import { UpgradePinnedBanner } from "./UpgradePinnedBanner";

const mockApi = {
  listServerUpgrades: vi.fn(),
  listSoftwareVersions: vi.fn(),
  getServerExposure: vi.fn(),
  getServerBranches: vi.fn(),
  planServerUpgrade: vi.fn(),
  prepareServerUpgradeTest: vi.fn(),
  applyServerUpgrade: vi.fn(),
  rollbackServerUpgrade: vi.fn(),
  stopBranchRun: vi.fn(),
  destroyBranchRun: vi.fn(),
  deleteServerBranch: vi.fn(),
};

vi.mock("@/services/api", () => ({
  ApiError: class ApiError extends Error {
    status: number;
    code: string;
    constructor(status: number, code: string, message: string) {
      super(message);
      this.status = status;
      this.code = code;
    }
  },
  createAuthenticatedApi: () => mockApi,
}));

const CLEAN_MATRIX: CompatibilityMatrixPayload = {
  source_mc: "1.21.1",
  target_mc: "1.21.4",
  source_loader: { id: "paper", version: "132" },
  target_loader: { id: "paper", version: "latest" },
  entries: [],
  bfs_depth_reached: 0,
  bfs_projects_resolved: 0,
  excluded_paths: [],
  kept_paths: [],
  has_blockers: false,
  blockers_count: 0,
  warnings_count: 0,
};

const UPGRADE_BASE: ServerUpgradeResponse = {
  id: "upg-wave2-1",
  server_id: "srv-wave2",
  kind: "server_upgrade",
  mode: "advanced",
  status: "planned",
  source_mc: "1.21.1",
  target_mc: "1.21.4",
  source_loader_id: "paper",
  source_loader_version: "132",
  target_loader_id: "paper",
  target_loader_version: "latest",
  target_lec_key: null,
  upgrade_branch: "feat",
  source_branch: "feat",
  in_place: true,
  targets_main: false,
  operation_id: null,
  journal_id: null,
  previous_main_sha: null,
  target_main_sha: null,
  pre_upgrade_backup_id: null,
  class_c_snapshot_id: null,
  data_template_id: null,
  plan: null,
  matrix: CLEAN_MATRIX,
  manual_blockers: [],
  pinned_until_confirm: false,
  health_gate_passed: false,
  reminder_72h_overdue: false,
  error_code: null,
  error_message: null,
  confirmed_at: null,
  rolled_back_at: null,
  created_at: "2026-12-04T00:00:00Z",
  updated_at: "2026-12-04T00:00:00Z",
};

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{`${loc.pathname}${loc.search}`}</div>;
}

function renderWithBranch(
  ui: React.ReactElement,
  branch: string,
  setBranch = vi.fn(),
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    setBranch,
    ...render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/servers/srv-wave2/settings?tab=lifecycle"]}>
          <ServerBranchContext.Provider
            value={{
              branch,
              setBranch,
              gitBacked: true,
              serverMode: "advanced",
            }}
          >
            <Routes>
              <Route
                path="*"
                element={
                  <>
                    {ui}
                    <LocationProbe />
                  </>
                }
              />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

describe("Track B — Branch-Aware Upgrade Policy UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-wave2",
      items: [],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.listSoftwareVersions.mockResolvedValue(["1.21.4", "1.21.1"]);
    mockApi.getServerExposure.mockResolvedValue(null);
    mockApi.getServerBranches.mockResolvedValue([
      { name: "main", runtime_status: "stopped", worktree_locked: false },
      { name: "feat", runtime_status: "stopped", worktree_locked: false },
    ]);
  });

  it("passes active branch, hides Apply to Live (main), upgrades offline branch in-place, and navigates to branch console", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      source_branch: "feat",
      upgrade_branch: "feat",
      in_place: true,
      targets_main: false,
    });
    mockApi.prepareServerUpgradeTest.mockResolvedValue({
      upgrade: {
        ...UPGRADE_BASE,
        status: "testing",
        source_branch: "feat",
        upgrade_branch: "feat",
        in_place: true,
        targets_main: false,
      },
      runtime: {
        runtime_id: "rt-1",
        server_id: "srv-wave2",
        branch_name: "feat",
        commit_sha: "abc123",
        container_name: "onx-feat",
        container_id: "cid-1",
        port_set: { game_port: 30100, rcon_port: 30101, query_port: 30102 },
        data_template_id: "tpl-1",
        allow_public_test_join: false,
        uncommitted_changes_warning: false,
        memory_max_mb: 2048,
        cpu_cores: 2,
      },
    });

    const { setBranch } = renderWithBranch(
      <SafeUpgradeWizardModal
        serverId="srv-wave2"
        isOpen
        onClose={onClose}
        serverMode="advanced"
        serverType="paper"
        currentMc="1.21.1"
      />,
      "feat",
    );

    expect(
      await screen.findByTestId("upgrade-branch-policy-banner"),
    ).toHaveTextContent("In-place branch upgrade: feat (offline)");

    const mcInput = screen.getByLabelText("Target Minecraft");
    await user.clear(mcInput);
    await user.type(mcInput, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));

    await waitFor(() =>
      expect(mockApi.planServerUpgrade).toHaveBeenCalledWith(
        "srv-wave2",
        expect.objectContaining({
          branch: "feat",
          target_mc: "1.21.4",
        }),
      ),
    );

    await user.click(await screen.findByTestId("continue-upgrade-btn"));

    // Step 3 must hide Apply to Live (main) completely
    expect(screen.queryByTestId("apply-upgrade-live-btn")).not.toBeInTheDocument();
    expect(screen.getByTestId("branch-scoped-upgrade-card")).toBeInTheDocument();
    const prepBtn = screen.getByTestId("prepare-upgrade-test-btn");
    expect(prepBtn).toHaveTextContent('Upgrade Branch "feat" & Boot Test');

    await user.click(prepBtn);

    await waitFor(() => {
      expect(setBranch).toHaveBeenCalledWith("feat");
      expect(onClose).toHaveBeenCalled();
      expect(screen.getByTestId("location-probe")).toHaveTextContent(
        "/servers/srv-wave2/console?branch=feat",
      );
    });
  });

  it("shows running-branch protection banner and staging label for online non-main branch", async () => {
    const user = userEvent.setup();
    mockApi.getServerBranches.mockResolvedValue([
      { name: "main", runtime_status: "stopped", worktree_locked: false },
      { name: "feat", runtime_status: "running", worktree_locked: true },
    ]);
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      source_branch: "feat",
      upgrade_branch: null,
      in_place: false,
      targets_main: false,
    });

    renderWithBranch(
      <SafeUpgradeWizardModal
        serverId="srv-wave2"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="paper"
        currentMc="1.21.1"
      />,
      "feat",
    );

    await waitFor(() =>
      expect(
        screen.getByTestId("upgrade-branch-policy-banner"),
      ).toHaveTextContent("Running branch protected: feat (online)"),
    );

    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await user.click(await screen.findByTestId("continue-upgrade-btn"));

    expect(screen.queryByTestId("apply-upgrade-live-btn")).not.toBeInTheDocument();
    expect(screen.getByTestId("prepare-upgrade-test-btn")).toHaveTextContent(
      'Create Staging Branch off "feat" & Boot Test',
    );
  });

  it("never deletes an in-place branch on Discard and suppresses Apply to Live in UpgradePinnedBanner", async () => {
    const user = userEvent.setup();
    const activeInPlace: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      status: "testing",
      source_branch: "feat",
      upgrade_branch: "feat",
      in_place: true,
      targets_main: false,
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-wave2",
      items: [activeInPlace],
      active_upgrade: activeInPlace,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.rollbackServerUpgrade.mockResolvedValue({
      ...activeInPlace,
      status: "cancelled",
    });

    renderWithBranch(<UpgradePinnedBanner serverId="srv-wave2" />, "feat");

    expect(await screen.findByTestId("upgrade-pinned-banner")).toHaveTextContent(
      'Branch "feat" upgraded and running',
    );
    expect(
      screen.queryByTestId("banner-apply-live-btn"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("banner-discard-upgrade-btn"));
    await user.click(await screen.findByRole("button", { name: /Confirm/i }));

    await waitFor(() =>
      expect(mockApi.rollbackServerUpgrade).toHaveBeenCalledWith(
        "srv-wave2",
        "upg-wave2-1",
        { reason: "operator discarded upgrade plan" },
      ),
    );
    expect(mockApi.deleteServerBranch).not.toHaveBeenCalled();
    expect(mockApi.destroyBranchRun).not.toHaveBeenCalled();
  });
});
