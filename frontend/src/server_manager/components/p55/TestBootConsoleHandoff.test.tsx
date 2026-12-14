import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useOperationStore } from "@/operations/stores/operationStore";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import type {
  CompatibilityMatrixPayload,
  ServerUpgradeResponse,
} from "@/server_manager/types";
import { SafeUpgradeWizardModal } from "./SafeUpgradeWizardModal";

const mockApi = {
  listServerUpgrades: vi.fn(),
  listSoftwareVersions: vi.fn(),
  getServerExposure: vi.fn(),
  getServerBranches: vi.fn(),
  getOperation: vi.fn(),
  planServerUpgrade: vi.fn(),
  applyServerUpgrade: vi.fn(),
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
  target_loader: { id: "paper", version: "222" },
  entries: [],
  bfs_depth_reached: 0,
  bfs_projects_resolved: 0,
  excluded_paths: [],
  kept_paths: [],
  has_blockers: false,
  blockers_count: 0,
  warnings_count: 0,
};

function makeApplyingUpgrade(mode: "simple" | "advanced"): ServerUpgradeResponse {
  return {
    id: `upg-${mode}-hg`,
    server_id: "srv-hg",
    kind: "server_upgrade",
    mode,
    status: "applying",
    source_mc: "1.21.1",
    target_mc: "1.21.4",
    source_loader_id: "paper",
    source_loader_version: "132",
    target_loader_id: "paper",
    target_loader_version: "222",
    target_lec_key: null,
    upgrade_branch: mode === "advanced" ? "upgrade-1.21.4" : null,
    source_branch: "main",
    in_place: false,
    targets_main: true,
    operation_id: `op-${mode}-hg`,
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
}

function makeHealthGateOp(opId: string) {
  return {
    id: opId,
    type: "SERVER_UPGRADE",
    target_type: "server",
    target_id: "srv-hg",
    actor_id: "usr-1",
    status: "RUNNING",
    idempotency_key: null,
    current_step_id: "HEALTH_GATE",
    last_event_seq: 4,
    failure_code: null,
    error_message: null,
    cancellation_requested: false,
    timeout_seconds: 1800,
    created_at: "2026-12-04T10:00:00Z",
    started_at: "2026-12-04T10:00:01Z",
    finished_at: null,
    elapsed_ms: 8500,
    steps: [
      {
        id: "s4",
        step_id: "HEALTH_GATE",
        sequence: 4,
        status: "IN_PROGRESS",
        progress: 0.4,
        elapsed_ms: 4000,
        message_key: "Booting server & running 5-check Test Boot",
        safe_to_retry: false,
        context: {},
        started_at: "2026-12-04T10:00:05Z",
        completed_at: null,
      },
    ],
    metadata: {},
  };
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{`${loc.pathname}${loc.search}`}</div>;
}

describe("SafeUpgradeWizardModal — Test Boot auto-navigation without auto-opening details", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useOperationStore.getState().reset();
    mockApi.listSoftwareVersions.mockResolvedValue(["1.21.4"]);
    mockApi.getServerExposure.mockResolvedValue(null);
    mockApi.getServerBranches.mockResolvedValue([]);
  });

  it("closes wizard and navigates to Console once per op in Simple mode without auto-opening details", async () => {
    const onClose = vi.fn();
    const active = makeApplyingUpgrade("simple");
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-hg",
      items: [active],
      active_upgrade: active,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.getOperation.mockResolvedValue(makeHealthGateOp("op-simple-hg"));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/servers/srv-hg/settings?tab=lifecycle"]}>
          <Routes>
            <Route
              path="*"
              element={
                <>
                  <SafeUpgradeWizardModal
                    serverId="srv-hg"
                    isOpen
                    onClose={onClose}
                    serverMode="simple"
                    serverType="paper"
                    currentMc="1.21.1"
                  />
                  <LocationProbe />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(useOperationStore.getState().activeDetailsId).toBeNull();
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("location-probe")).toHaveTextContent(
        "/servers/srv-hg/console",
      );
    });

    // Subsequent operation store updates for the same operation must NOT re-trigger navigation or onClose
    useOperationStore.getState().setOperation({
      ...(makeHealthGateOp("op-simple-hg") as unknown as Parameters<
        ReturnType<typeof useOperationStore.getState>["setOperation"]
      >[0]),
      last_event_seq: 4,
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("switches to main, closes wizard, and navigates to Console in Advanced main upgrade without auto-opening details", async () => {
    const onClose = vi.fn();
    const setBranch = vi.fn();
    const active = makeApplyingUpgrade("advanced");
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-hg",
      items: [active],
      active_upgrade: active,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.getOperation.mockResolvedValue(makeHealthGateOp("op-advanced-hg"));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/servers/srv-hg/settings?tab=lifecycle&branch=upgrade-1.21.4"]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
              branch: "upgrade-1.21.4",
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
                    <SafeUpgradeWizardModal
                      serverId="srv-hg"
                      isOpen
                      onClose={onClose}
                      serverMode="advanced"
                      serverType="paper"
                      currentMc="1.21.1"
                    />
                    <LocationProbe />
                  </>
                }
              />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(setBranch).toHaveBeenCalledWith("main");
      expect(useOperationStore.getState().activeDetailsId).toBeNull();
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("location-probe")).toHaveTextContent(
        "/servers/srv-hg/console",
      );
    });
  });

  it("switches to spawned staging branch and navigates to branch Console without auto-opening details when Test Boot starts for online non-main upgrade", async () => {
    const onClose = vi.fn();
    const setBranch = vi.fn();
    const active: ServerUpgradeResponse = {
      ...makeApplyingUpgrade("advanced"),
      id: "upg-online-branch-hg",
      operation_id: "op-online-branch-hg",
      source_branch: "test",
      upgrade_branch: null,
      in_place: false,
      targets_main: false,
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-hg",
      items: [active],
      active_upgrade: active,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    const baseOp = makeHealthGateOp("op-online-branch-hg");
    mockApi.getOperation.mockResolvedValue({
      ...baseOp,
      steps: [
        {
          ...baseOp.steps[0],
          context: { branch: "upgrade-1.21.4" },
        },
      ],
      metadata: { branch: "test", targets_main: false },
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/servers/srv-hg/settings?tab=lifecycle&branch=test"]}>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
              branch: "test",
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
                    <SafeUpgradeWizardModal
                      serverId="srv-hg"
                      isOpen
                      onClose={onClose}
                      serverMode="advanced"
                      serverType="paper"
                      currentMc="1.21.1"
                    />
                    <LocationProbe />
                  </>
                }
              />
            </Routes>
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(setBranch).toHaveBeenCalledWith("upgrade-1.21.4");
      expect(useOperationStore.getState().activeDetailsId).toBeNull();
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("location-probe")).toHaveTextContent(
        "/servers/srv-hg/console?branch=upgrade-1.21.4",
      );
    });
  });
});
