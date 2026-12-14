import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useOperationStore } from "@/operations/stores/operationStore";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import type {
  CompatibilityMatrixPayload,
  ServerUpgradeResponse,
} from "@/server_manager/types";
import { SafeUpgradeWizardModal } from "./SafeUpgradeWizardModal";
import { UpgradePinnedBanner } from "./UpgradePinnedBanner";

const mockApi = {
  getMe: vi.fn(),
  listServerUpgrades: vi.fn(),
  listSoftwareVersions: vi.fn(),
  getServerExposure: vi.fn(),
  getServerBranches: vi.fn(),
  getOperation: vi.fn(),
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
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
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
    useOperationStore.getState().reset();
    mockApi.getMe.mockResolvedValue({
      user_id: "admin-1",
      email: "admin@example.com",
      display_name: "Admin",
      roles: ["admin"],
      permissions: ["*"],
      is_active: true,
      created_at: "2026-01-01T00:00:00Z",
      last_login_at: null,
      all_servers_access: true,
      assigned_server_ids: [],
      denied_permissions: [],
    });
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

  it("runs offline branch upgrade via tracked SERVER_UPGRADE stepper and auto-navigates only when HEALTH_GATE starts", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      source_branch: "feat",
      upgrade_branch: "feat",
      in_place: true,
      targets_main: false,
    });
    mockApi.applyServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "applying",
      operation_id: "op-branch-feat-1",
      source_branch: "feat",
      upgrade_branch: "feat",
      in_place: true,
      targets_main: false,
    });
    mockApi.getOperation
      .mockResolvedValueOnce({
        id: "op-branch-feat-1",
        type: "SERVER_UPGRADE",
        target_type: "server",
        target_id: "srv-wave2",
        actor_id: "usr-1",
        status: "RUNNING",
        idempotency_key: null,
        current_step_id: "PREPARE_AND_DOWNLOAD",
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        cancellation_requested: false,
        timeout_seconds: 900,
        created_at: "2026-12-04T00:00:00Z",
        started_at: "2026-12-04T00:00:01Z",
        finished_at: null,
        elapsed_ms: 1200,
        steps: [
          {
            id: "s1",
            step_id: "PREPARE_AND_DOWNLOAD",
            sequence: 1,
            status: "IN_PROGRESS",
            progress: 0.5,
            elapsed_ms: 1200,
            message_key: "Downloading target server core, runtime cache & addons",
            safe_to_retry: false,
            context: {
              artifacts: [
                { name: "paper-1.21.4.jar", kind: "server_core", status: "cached", progress_pct: 100 },
              ],
            },
            started_at: "2026-12-04T00:00:01Z",
            completed_at: null,
          },
        ],
        metadata: { branch: "feat", targets_main: false },
      })
      .mockResolvedValue({
        id: "op-branch-feat-1",
        type: "SERVER_UPGRADE",
        target_type: "server",
        target_id: "srv-wave2",
        actor_id: "usr-1",
        status: "RUNNING",
        idempotency_key: null,
        current_step_id: "HEALTH_GATE",
        last_event_seq: 3,
        failure_code: null,
        error_message: null,
        cancellation_requested: false,
        timeout_seconds: 900,
        created_at: "2026-12-04T00:00:00Z",
        started_at: "2026-12-04T00:00:01Z",
        finished_at: null,
        elapsed_ms: 4500,
        steps: [
          {
            id: "s3",
            step_id: "HEALTH_GATE",
            sequence: 3,
            status: "IN_PROGRESS",
            progress: 0.2,
            elapsed_ms: 500,
            message_key: "Booting isolated branch container & verifying readiness",
            safe_to_retry: false,
            context: { branch: "feat" },
            started_at: "2026-12-04T00:00:04Z",
            completed_at: null,
          },
        ],
        metadata: { branch: "feat", targets_main: false },
      });

    renderWithBranch(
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
    ).toHaveTextContent("In-place branch update: feat");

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

    // Step 3 must hide Apply to Live (main), async checkbox, and premature Open Branch Console
    expect(screen.queryByTestId("apply-upgrade-live-btn")).not.toBeInTheDocument();
    expect(screen.queryByTestId("upgrade-async-checkbox")).not.toBeInTheDocument();
    expect(screen.queryByTestId("switch-to-upgrade-branch-btn")).not.toBeInTheDocument();
    expect(screen.getByTestId("branch-scoped-upgrade-card")).toBeInTheDocument();
    const applyBtn = screen.getByTestId("apply-branch-upgrade-btn");
    expect(applyBtn).toHaveTextContent('Upgrade Branch "feat"');

    await user.click(applyBtn);

    await waitFor(() =>
      expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith(
        "srv-wave2",
        "upg-wave2-1",
        {
          resolved_conflicts: {},
          async_mode: true,
          run_health_gate: true,
        },
      ),
    );

    // Live OperationStepper mounts during PREPARE_AND_DOWNLOAD and does NOT navigate yet
    expect(await screen.findByTestId("upgrade-live-progress-card")).toBeInTheDocument();
    expect(screen.getByText("paper-1.21.4.jar")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      "/servers/srv-wave2/settings?tab=lifecycle",
    );

    // Once HEALTH_GATE becomes active on next poll, auto-navigates to branch console without auto-opening details
    await waitFor(
      () => {
        expect(useOperationStore.getState().activeDetailsId).toBeNull();
        expect(onClose).toHaveBeenCalledTimes(1);
        expect(screen.getByTestId("location-probe")).toHaveTextContent(
          "/servers/srv-wave2/console?branch=feat",
        );
      },
      { timeout: 4000 },
    );
  });

  it("shows running-branch protection banner and clean Stage & Upgrade label for online non-main branch", async () => {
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
      ).toHaveTextContent("Running branch protected: feat"),
    );

    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await user.click(await screen.findByTestId("continue-upgrade-btn"));

    expect(screen.queryByTestId("apply-upgrade-live-btn")).not.toBeInTheDocument();
    expect(screen.queryByTestId("upgrade-async-checkbox")).not.toBeInTheDocument();
    expect(screen.getByTestId("apply-branch-upgrade-btn")).toHaveTextContent(
      "Stage & Upgrade on New Branch",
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

  it("defaults non-main branch Test Boot checkbox to checked and sends run_health_gate: false when unchecked", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      in_place: true,
      targets_main: false,
    });
    mockApi.applyServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "applying",
      operation_id: "op-branch-skip-hg",
    });
    mockApi.getOperation.mockResolvedValue({
      id: "op-branch-skip-hg",
      type: "SERVER_UPGRADE",
      target_type: "server",
      target_id: "srv-wave2",
      actor_id: "usr-1",
      status: "COMPLETED",
      idempotency_key: null,
      current_step_id: "FINALIZE",
      last_event_seq: 4,
      failure_code: null,
      error_message: null,
      cancellation_requested: false,
      timeout_seconds: 900,
      created_at: "2026-12-04T00:00:00Z",
      started_at: "2026-12-04T00:00:01Z",
      finished_at: "2026-12-04T00:00:03Z",
      elapsed_ms: 2000,
      steps: [],
      metadata: { branch: "feat", targets_main: false, run_health_gate: false },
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

    const mcInput = await screen.findByLabelText("Target Minecraft");
    await user.clear(mcInput);
    await user.type(mcInput, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));

    // Open collapsed Advanced Options on Step 2 and disable Test Boot
    await user.click(await screen.findByTestId("upgrade-step2-advanced-options-toggle"));
    const checkbox = await screen.findByTestId("upgrade-run-health-gate-toggle");
    expect(checkbox).toBeChecked();
    await user.click(checkbox);
    expect(checkbox).not.toBeChecked();

    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    await user.click(screen.getByTestId("apply-branch-upgrade-btn"));
    await waitFor(() => {
      expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith(
        "srv-wave2",
        "upg-wave2-1",
        expect.objectContaining({
          async_mode: true,
          run_health_gate: false,
        }),
      );
    });
    expect(screen.getByTestId("location-probe").textContent).not.toContain("/console");
  });
});
