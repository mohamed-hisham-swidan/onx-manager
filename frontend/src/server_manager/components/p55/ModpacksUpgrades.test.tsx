import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError } from "@/services/api";
import type {
  CompatibilityMatrixPayload,
  InstallPlanPayload,
  MatrixEntryItem,
  ModpackInspectResponse,
  ServerP55SettingsResponse,
  ServerUpgradeListResponse,
  ServerUpgradeResponse,
} from "@/server_manager/types";
import { ServerP55SettingsCard } from "./ServerP55SettingsCard";
import { ModpackInstallWizardModal } from "./ModpackInstallWizardModal";
import { SafeUpgradeWizardModal } from "./SafeUpgradeWizardModal";
import { UpgradePinnedBanner } from "./UpgradePinnedBanner";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useOperationStore } from "@/operations/stores/operationStore";
import { dispatchModpackArchiveProgress } from "@/websocket/modpackArchiveProgress";

const mockApi = {
  getMe: vi.fn(),
  getCurseForgeIntegrationStatus: vi.fn(),
  setCurseForgeIntegrationKey: vi.fn(),
  deleteCurseForgeIntegrationKey: vi.fn(),
  listLecEntries: vi.fn(),
  prewarmLecEntry: vi.fn(),
  gcLecEntries: vi.fn(),
  getServerP55Settings: vi.fn(),
  updateServerP55Settings: vi.fn(),
  inspectModpack: vi.fn(),
  installModpack: vi.fn(),
  getOperation: vi.fn(),
  listServerUpgrades: vi.fn(),
  getServerUpgrade: vi.fn(),
  planServerUpgrade: vi.fn(),
  resolveUpgradeManualUpload: vi.fn(),
  prepareServerUpgradeTest: vi.fn(),
  applyServerUpgrade: vi.fn(),
  confirmServerUpgrade: vi.fn(),
  rollbackServerUpgrade: vi.fn(),
  stopBranchRun: vi.fn(),
  destroyBranchRun: vi.fn(),
  deleteServerBranch: vi.fn(),
  getServerBranches: vi.fn(),
  getServerExposure: vi.fn(),
};

vi.mock("@/services/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api")>();
  return {
    ...actual,
    createAuthenticatedApi: () => mockApi,
  };
});

vi.mock("@/stores/toastStore", () => ({
  toast: vi.fn(),
  useToastStore: vi.fn(() => ({ toasts: [], dismiss: vi.fn() })),
}));

function makeClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function renderWithProviders(ui: React.ReactElement) {
  return render(
    <QueryClientProvider client={makeClient()}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

function resetApi() {
  for (const fn of Object.values(mockApi)) fn.mockReset();
  mockApi.getServerBranches.mockResolvedValue([]);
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
}

const P55_SETTINGS: ServerP55SettingsResponse = {
  server_id: "srv-p55",
  health_gate_boot_timeout_seconds: 300,
  install_optional_server_files: true,
  allow_experimental_paper_builds: false,
  download_host_allowlist: [],
  default_allowed_hosts: ["cdn.modrinth.com", "edge.forgecdn.net"],
};

const PLAN: InstallPlanPayload = {
  source: "modrinth",
  project_id: "test-pack",
  version_id: "v1",
  version_label: "Test Pack 1.0",
  index_sha256: "index123",
  mc_version: "1.21.4",
  loader_id: "fabric",
  loader_version: "0.16.9",
  files: [
    {
      path: "mods/example-mod.jar",
      sha1: "sha1file",
      sha512: "sha512file",
      sha256: "sha256file",
      size: 2048,
      downloads: ["https://cdn.modrinth.com/example-mod.jar"],
      env_server: "required",
      optional: false,
      origin: "modrinth",
      project_id: "example",
      version_id: "v2",
      source_layer: "index",
      curseforge_project_id: null,
      curseforge_file_id: null,
    },
  ],
  overrides: [
    {
      path: "config/example.toml",
      archive_path: "overrides/config/example.toml",
      source_layer: "overrides",
      classification: "routed_cas",
      sha256: "sha256override",
      sha512: "sha512override",
      sha1: "sha1override",
      size: 512,
    },
  ],
  manual_blockers: [],
  skipped_client_files: ["mods/sodium.jar"],
  skipped_optional_files: [],
  skipped_client_override_jars: [],
  discarded_paths: [],
  warnings: [],
};

const INSPECTION: ModpackInspectResponse = {
  server_id: "srv-p55",
  staged_pack_id: "staged-pack-1",
  source: "modrinth",
  mc_version: "1.21.4",
  loader_id: "fabric",
  loader_version: "0.16.9",
  has_unresolved_blockers: false,
  plan: PLAN,
};

const MANUAL_BLOCKER = {
  path: "mods/manual.jar",
  filename: "manual.jar",
  project_id: 4242,
  file_id: 77,
  webpage_url: "https://www.curseforge.com/minecraft/mc-mods/manual/files/77",
  expected_size: 4096,
  expected_sha1: "manualsha1",
  expected_sha512: "manualsha512",
  required: true,
  reason: "downloadUrl: null",
  blocker_type: "manual_download_required",
  resolved: false,
  resolved_sha256: null,
};

const BLOCKED_INSPECTION: ModpackInspectResponse = {
  ...INSPECTION,
  has_unresolved_blockers: true,
  plan: { ...PLAN, manual_blockers: [MANUAL_BLOCKER] },
};

const UPGRADE_BASE: ServerUpgradeResponse = {
  id: "upgrade-1",
  server_id: "srv-p55",
  kind: "upgrade",
  mode: "simple",
  status: "planned",
  source_mc: "1.20.4",
  target_mc: "1.21.4",
  source_loader_id: "fabric",
  source_loader_version: "0.15.0",
  target_loader_id: "fabric",
  target_loader_version: "0.16.9",
  target_lec_key: null,
  upgrade_branch: null,
  operation_id: null,
  journal_id: null,
  previous_main_sha: null,
  target_main_sha: null,
  pre_upgrade_backup_id: null,
  class_c_snapshot_id: null,
  data_template_id: null,
  plan: null,
  matrix: null,
  manual_blockers: null,
  pinned_until_confirm: false,
  health_gate_passed: false,
  reminder_72h_overdue: false,
  error_code: null,
  error_message: null,
  confirmed_at: null,
  rolled_back_at: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

function rolledBackOutcome(
  overrides: Partial<ServerUpgradeResponse> = {},
): ServerUpgradeResponse {
  const now = new Date().toISOString();
  return {
    ...UPGRADE_BASE,
    id: "upg-rb-outcome",
    status: "rolled_back",
    error_message: "Test Boot failed; automatically rolled back.",
    created_at: now,
    updated_at: now,
    ...overrides,
  };
}

function outcomeList(item: ServerUpgradeResponse): ServerUpgradeListResponse {
  return {
    server_id: "srv-p55",
    items: [item],
    active_upgrade: null,
    banner_active: false,
    reminder_72h_overdue: false,
  };
}

const WARNING_ENTRY: MatrixEntryItem = {
  path: "mods/UnresolvedLib.jar",
  status: "warning: unresolved_carried",
  origin: "modrinth",
  source_sha256: "srcwarning",
  source_sha512: null,
  source_project_id: "unresolved",
  source_version_id: "v1",
  target_sha256: null,
  target_sha512: null,
  target_sha1: null,
  target_size: null,
  target_project_id: null,
  target_version_id: null,
  target_version_number: null,
  download_url: null,
  required_by: [],
  detail: "Could not resolve against target loader",
  manual_blocker: null,
  excluded_by_operator: false,
  is_blocker: false,
};

const BROKEN_ENTRY: MatrixEntryItem = {
  path: "mods/BrokenMod.jar",
  status: "blocker: no_target_build",
  origin: "modrinth",
  source_sha256: "srcbroken",
  source_sha512: null,
  source_project_id: "broken",
  source_version_id: "v1",
  target_sha256: null,
  target_sha512: null,
  target_sha1: null,
  target_size: null,
  target_project_id: null,
  target_version_id: null,
  target_version_number: null,
  download_url: null,
  required_by: [],
  detail: "No build for MC 1.21.4",
  manual_blocker: null,
  excluded_by_operator: false,
  is_blocker: true,
};

const MANUAL_ENTRY: MatrixEntryItem = {
  ...BROKEN_ENTRY,
  path: "mods/manual.jar",
  status: "blocker: manual_download_required",
  manual_blocker: MANUAL_BLOCKER,
  detail: "Manual download required",
};

const BLOCKED_MATRIX: CompatibilityMatrixPayload = {
  source_mc: "1.20.4",
  target_mc: "1.21.4",
  source_loader: { id: "fabric", version: "0.15.0" },
  target_loader: { id: "fabric", version: "0.16.9" },
  entries: [WARNING_ENTRY, BROKEN_ENTRY, MANUAL_ENTRY],
  bfs_depth_reached: 2,
  bfs_projects_resolved: 8,
  excluded_paths: [],
  has_blockers: true,
  blockers_count: 2,
  warnings_count: 1,
};

const CLEAN_MATRIX: CompatibilityMatrixPayload = {
  ...BLOCKED_MATRIX,
  entries: [WARNING_ENTRY, BROKEN_ENTRY].map((entry) => ({
    ...entry,
    is_blocker: false,
    status: entry.path === "mods/BrokenMod.jar" ? "remove" : entry.status,
  })),
  has_blockers: false,
  blockers_count: 0,
};

describe("Upgrade & Modpack Settings Card", () => {
  beforeEach(resetApi);

  it("loads settings without a duplicate boot timeout input, edits toggles and custom hosts, then saves without the removed boot field", async () => {
    const user = userEvent.setup();
    mockApi.getServerP55Settings.mockResolvedValue(P55_SETTINGS);
    mockApi.updateServerP55Settings.mockResolvedValue({
      ...P55_SETTINGS,
      install_optional_server_files: false,
      download_host_allowlist: ["mirror.example.com"],
    });

    renderWithProviders(<ServerP55SettingsCard serverId="srv-p55" serverType="fabric" />);

    expect(
      await screen.findByRole("switch", { name: "Install Optional Server Files" }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Boot Check Timeout")).not.toBeInTheDocument();
    expect(document.getElementById("p55-health-timeout")).toBeNull();
    expect(screen.queryByText(/300–900/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("switch", { name: "Allow Experimental Paper Builds" }),
    ).not.toBeInTheDocument();
    // Default hosts sit inside a collapsed disclosure by default
    expect(screen.queryByText("cdn.modrinth.com")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /View 2 default hosts/i }));
    expect(screen.getByText("cdn.modrinth.com")).toBeInTheDocument();

    await user.click(
      screen.getByRole("switch", { name: "Install Optional Server Files" }),
    );

    await user.type(
      screen.getByPlaceholderText("mirror.example.com"),
      "mirror.example.com",
    );
    await user.click(screen.getByRole("button", { name: "Add Host" }));
    expect(screen.getByText("mirror.example.com")).toBeInTheDocument();

    await user.click(screen.getByTestId("save-p55-settings-btn"));
    await waitFor(() =>
      expect(mockApi.updateServerP55Settings).toHaveBeenCalledWith(
        "srv-p55",
        expect.objectContaining({
          install_optional_server_files: false,
          download_host_allowlist: ["mirror.example.com"],
        }),
      ),
    );
    expect(mockApi.updateServerP55Settings.mock.calls[0][1]).not.toHaveProperty(
      "health_gate_boot_timeout_seconds",
    );
  });

  it("rejects scheme, port, wildcard, and IP-literal hostnames client-side", async () => {
    const user = userEvent.setup();
    mockApi.getServerP55Settings.mockResolvedValue(P55_SETTINGS);

    renderWithProviders(<ServerP55SettingsCard serverId="srv-p55" />);

    const input = await screen.findByPlaceholderText("mirror.example.com");
    await user.type(input, "https://mirror.example.com:8080");
    await user.click(screen.getByRole("button", { name: "Add Host" }));

    expect(
      screen.getByText(
        "Enter a lowercase domain hostname only (no scheme, port, wildcard, or IP literal).",
      ),
    ).toBeInTheDocument();
    expect(mockApi.updateServerP55Settings).not.toHaveBeenCalled();
  });

  it("gates optional server files to modded loaders and experimental Paper builds to exact Paper only", async () => {
    const user = userEvent.setup();
    mockApi.getServerP55Settings.mockResolvedValue(P55_SETTINGS);
    const { unmount } = renderWithProviders(
      <ServerP55SettingsCard serverId="srv-p55" serverType="fabric" />,
    );
    expect(
      await screen.findByRole("switch", { name: "Install Optional Server Files" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("switch", { name: "Allow Experimental Paper Builds" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Boot Check Timeout")).not.toBeInTheDocument();
    unmount();

    mockApi.getServerP55Settings.mockResolvedValue(P55_SETTINGS);
    mockApi.updateServerP55Settings.mockResolvedValue({
      ...P55_SETTINGS,
      allow_experimental_paper_builds: true,
    });
    const paperRender = renderWithProviders(
      <ServerP55SettingsCard serverId="srv-p55" serverType="paper" />,
    );
    expect(
      await screen.findByRole("switch", { name: "Allow Experimental Paper Builds" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("switch", { name: "Install Optional Server Files" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Boot Check Timeout")).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("switch", { name: "Allow Experimental Paper Builds" }),
    );
    await user.click(screen.getByTestId("save-p55-settings-btn"));
    await waitFor(() =>
      expect(mockApi.updateServerP55Settings).toHaveBeenCalledWith(
        "srv-p55",
        expect.objectContaining({ allow_experimental_paper_builds: true }),
      ),
    );
    expect(mockApi.updateServerP55Settings.mock.calls[0][1]).not.toHaveProperty(
      "health_gate_boot_timeout_seconds",
    );
    paperRender.unmount();

    for (const serverType of ["purpur", "spigot", "folia"]) {
      mockApi.getServerP55Settings.mockResolvedValue(P55_SETTINGS);
      const purpurRender = renderWithProviders(
        <ServerP55SettingsCard serverId="srv-p55" serverType={serverType} />,
      );
      expect(
        await screen.findByText("Extra Allowed Download Hosts"),
        serverType,
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("switch", { name: "Allow Experimental Paper Builds" }),
        serverType,
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("switch", { name: "Install Optional Server Files" }),
        serverType,
      ).not.toBeInTheDocument();
      purpurRender.unmount();
    }

    mockApi.getServerP55Settings.mockResolvedValue(P55_SETTINGS);
    renderWithProviders(<ServerP55SettingsCard serverId="srv-p55" serverType="Paper" />);
    expect(
      await screen.findByRole("switch", { name: "Allow Experimental Paper Builds" }),
    ).toBeInTheDocument();
  });
});

describe("ModpackInstallWizardModal", () => {
  beforeEach(resetApi);

  const caveHorror = {
    projectId: "cave-horror-project",
    versionId: "cave-horror-version",
    title: "Cave Horror Project",
    iconUrl: "https://cdn.modrinth.com/data/cave-horror/icon.png",
  };

  it("focuses a preselected download, counts elapsed time, and ignores completion after Cancel", async () => {
    vi.useFakeTimers({
      toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "performance"],
    });
    let signal: AbortSignal | undefined;
    let inspectionId: string;
    mockApi.inspectModpack.mockImplementation((_id, _source, options) => {
      signal = options.signal;
      inspectionId = options.inspectionId;
      return new Promise((resolve) => setTimeout(() => resolve(INSPECTION), 3000));
    });
    const { unmount } = renderWithProviders(
      <ModpackInstallWizardModal
        serverId="srv-p55"
        initialModrinthVersion={caveHorror}
        isOpen
        onClose={vi.fn()}
      />,
    );
    try {
      expect(screen.getByText("Inspecting", { exact: true })).toBeInTheDocument();
      expect(screen.getByText("Downloading & inspecting Cave Horror Project…")).toBeInTheDocument();
      expect(screen.queryByLabelText("Search Modrinth modpacks")).not.toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(2000));
      expect(screen.getByText("Elapsed: 0:02")).toBeInTheDocument();
      const progress = screen.getByRole("progressbar", { name: "Modpack archive download" });
      expect(progress).not.toHaveAttribute("aria-valuenow");
      expect(document.querySelector(`img[src="${caveHorror.iconUrl}"]`)).toBeInTheDocument();
      const sample = {
        server_id: "srv-p55", inspection_id: inspectionId!,
        bytes_done: 25 << 20, bytes_total: 50 << 20, speed_bps: 1 << 20,
      };
      act(() => dispatchModpackArchiveProgress({ ...sample, inspection_id: "unrelated" }));
      expect(progress).not.toHaveAttribute("aria-valuenow");
      act(() => dispatchModpackArchiveProgress(sample));
      expect(progress).toHaveAttribute("aria-valuenow", "50");
      expect(screen.getByText(/50% · 25.0 MB \/ 50.0 MB · 1.00 MB\/s/)).toBeInTheDocument();
      expect(screen.queryByText(/Elapsed:/)).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: /^Cancel inspection$/ }));
      expect(signal?.aborted).toBe(true);
      expect(screen.getByLabelText("Search Modrinth modpacks")).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(1000));
      expect(screen.queryByRole("button", { name: "Back to Selection" })).not.toBeInTheDocument();
      expect(screen.queryByText(/Downloading & inspecting/)).not.toBeInTheDocument();
    } finally {
      unmount();
      vi.useRealTimers();
    }
  });

  it("shows stall/retrying feedback while the archive download stalls", async () => {
    let inspectionId = "";
    mockApi.inspectModpack.mockImplementation((_id: string, _source: unknown, options: { inspectionId?: string }) => {
      inspectionId = options.inspectionId ?? "";
      return new Promise(() => {});
    });
    const { unmount } = renderWithProviders(
      <ModpackInstallWizardModal
        serverId="srv-p55"
        initialModrinthVersion={caveHorror}
        isOpen
        onClose={vi.fn()}
      />,
    );
    try {
      expect(
        await screen.findByText(/Downloading & inspecting Cave Horror Project/),
      ).toBeInTheDocument();
      act(() =>
        dispatchModpackArchiveProgress({
          server_id: "srv-p55",
          inspection_id: inspectionId,
          bytes_done: 49 << 20,
          bytes_total: 50 << 20,
          speed_bps: 0,
          status: "stalled",
          retry_attempt: 0,
          max_retries: 3,
        }),
      );
      expect(screen.getByTestId("modpack-download-stalled")).toHaveTextContent(
        /Connection stalled/,
      );
      act(() =>
        dispatchModpackArchiveProgress({
          server_id: "srv-p55",
          inspection_id: inspectionId,
          bytes_done: 49 << 20,
          bytes_total: 50 << 20,
          speed_bps: 0,
          status: "retrying",
          retry_attempt: 2,
          max_retries: 3,
        }),
      );
      expect(screen.getByTestId("modpack-download-retrying")).toHaveTextContent(
        "Connection stalled — retrying (attempt 2/3)…",
      );
    } finally {
      unmount();
    }
  });

  it("shows a readable inspection error and retries the same pack on the same branch", async () => {
    const user = userEvent.setup();
    const message = "Could not finish downloading pack.mrpack — the connection timed out or stalled. Try again.";
    mockApi.inspectModpack
      .mockRejectedValueOnce(new ApiError(502, "DOWNLOAD_ERROR", message, { internal: "raw-payload" }))
      .mockResolvedValueOnce(INSPECTION);
    renderWithProviders(
      <ModpackInstallWizardModal
        serverId="srv-p55"
        branch="modpack-test"
        initialModrinthVersion={caveHorror}
        isOpen
        onClose={vi.fn()}
      />,
    );

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(alert).not.toHaveTextContent(/raw-payload|internal/);
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "Back to Selection" })).toBeInTheDocument();
    expect(mockApi.inspectModpack).toHaveBeenNthCalledWith(
      2,
      "srv-p55",
      { modrinthVersionId: caveHorror.versionId, modrinthProjectId: caveHorror.projectId },
      expect.objectContaining({ branch: "modpack-test" }),
    );
  });

  it("inspects an .mrpack preview before writing, then installs", async () => {
    const user = userEvent.setup();
    mockApi.inspectModpack.mockResolvedValue(INSPECTION);
    mockApi.installModpack.mockResolvedValue({
      server_id: "srv-p55",
      upgrade_id: "upgrade-1",
      status: "applied",
      mc_version: "1.21.4",
      loader_id: "fabric",
      loader_version: "0.16.9",
      lec_key: "fabric/1.21.4/0.16.9/1.0.1",
      files_installed: 1,
      base_overrides_count: 1,
      commit_sha: "commit-sha-1",
      operation_id: null,
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    await waitFor(() =>
      expect(mockApi.inspectModpack).toHaveBeenCalledWith(
        "srv-p55",
        expect.any(File),
        expect.objectContaining({
          format: "auto",
          install_optional_server_files: false,
        }),
      ),
    );
    expect(await screen.findByText("Test Pack 1.0")).toBeInTheDocument();
    expect(screen.getByText("MC 1.21.4")).toBeInTheDocument();
    // Open collapsed "Inspect pack files" disclosure to inspect mods & client-only tabs
    await user.click(screen.getByTestId("modpack-inspect-files-toggle"));
    expect(screen.getAllByText("mods/example-mod.jar").length).toBeGreaterThan(0);
    await user.click(screen.getByRole("tab", { name: /Filtered Client-Only/i }));
    expect(screen.getAllByText("mods/sodium.jar").length).toBeGreaterThan(0);

    await user.click(screen.getByTestId("confirm-install-modpack-btn"));
    await waitFor(() =>
      expect(mockApi.installModpack).toHaveBeenCalledWith("srv-p55", {
        staged_pack_id: "staged-pack-1",
        build_lec: false,
        async_mode: true,
      }),
    );
    expect(
      await screen.findByText("Modpack installed"),
    ).toBeInTheDocument();
    expect(screen.getByText(/1 server mods and 1 config\/override files installed/i)).toBeInTheDocument();
  });

  it("sends active branch, renders target branch badge, and invalidates branch queries", async () => {
    const user = userEvent.setup();
    mockApi.inspectModpack.mockResolvedValue(INSPECTION);
    mockApi.installModpack.mockResolvedValue({
      server_id: "srv-p55",
      upgrade_id: "upgrade-br-1",
      status: "confirmed",
      mc_version: "1.21.4",
      loader_id: "fabric",
      loader_version: "0.16.9",
      lec_key: "fabric/1.21.4/0.16.9/1.0.1",
      files_installed: 1,
      base_overrides_count: 1,
      commit_sha: "branch-sha-1",
      operation_id: null,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <ModpackInstallWizardModal
            serverId="srv-p55"
            branch="add_modback"
            isOpen
            onClose={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    expect(await screen.findByTestId("modpack-summary-header")).toBeInTheDocument();

    await user.click(screen.getByTestId("confirm-install-modpack-btn"));
    await waitFor(() =>
      expect(mockApi.installModpack).toHaveBeenCalledWith("srv-p55", {
        staged_pack_id: "staged-pack-1",
        branch: "add_modback",
        build_lec: false,
        async_mode: true,
      }),
    );

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["plugins", "list", "srv-p55", "add_modback"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["versioning", "branches", "srv-p55"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["versioning", "branch-runtime", "srv-p55", "add_modback"],
    });
  });

  it("renders the CurseForge API key callout with a deep link on 409", async () => {
    const user = userEvent.setup();
    mockApi.inspectModpack.mockRejectedValue(
      new ApiError(
        409,
        "CURSEFORGE_API_KEY_MISSING",
        "CurseForge API key is not configured",
      ),
    );

    renderWithProviders(
      <ModpackInstallWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        initialFormat="curseforge"
      />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.zip", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    expect(
      await screen.findByTestId("curseforge-key-missing-alert"),
    ).toBeInTheDocument();
    const link = screen.getByRole("link", {
      name: /Configure CurseForge API Key/i,
    });
    expect(link).toHaveAttribute("href", "/settings?tab=integrations");
  });

  it("disables install until a manual-download blocker is uploaded and verified", async () => {
    const user = userEvent.setup();
    mockApi.inspectModpack.mockResolvedValue(BLOCKED_INSPECTION);
    mockApi.resolveUpgradeManualUpload.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "planned",
      manual_blockers: [{ ...MANUAL_BLOCKER, resolved: true, resolved_sha256: "resolvedhash" }],
    });
    mockApi.installModpack.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "applied",
      files_installed: 2,
      base_overrides_count: 0,
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.zip", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    expect(await screen.findByTestId("modpack-manual-blockers")).toBeInTheDocument();
    expect(screen.getByTestId("confirm-install-modpack-btn")).toBeDisabled();
    expect(
      screen.getByText("Upload required files above to continue"),
    ).toBeInTheDocument();

    await user.upload(
      screen.getByTestId("manual-upload-input-77"),
      new File(["manual"], "manual.jar", { type: "application/java-archive" }),
    );

    await waitFor(() =>
      expect(mockApi.resolveUpgradeManualUpload).toHaveBeenCalledWith(
        "srv-p55",
        "staged-pack-1",
        expect.any(File),
        { file_id: 77, path: "mods/manual.jar" },
      ),
    );
    expect(await screen.findByText("Verified")).toBeInTheDocument();
    expect(screen.getByTestId("confirm-install-modpack-btn")).toBeEnabled();
  });

  it("refreshes manual blockers when install returns 409 MANUAL_DOWNLOAD_REQUIRED", async () => {
    const user = userEvent.setup();
    mockApi.inspectModpack.mockResolvedValue(INSPECTION);
    mockApi.installModpack.mockRejectedValue(
      new ApiError(409, "MANUAL_DOWNLOAD_REQUIRED", "Manual download required"),
    );
    mockApi.getServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      manual_blockers: [MANUAL_BLOCKER],
      status: "awaiting_manual_uploads",
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.zip", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));
    await screen.findByText("Test Pack 1.0");

    await user.click(screen.getByTestId("confirm-install-modpack-btn"));
    await waitFor(() =>
      expect(mockApi.getServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "staged-pack-1",
      ),
    );
    expect(await screen.findByTestId("modpack-manual-blockers")).toBeInTheDocument();
    expect(
      screen.getByText(
        "CurseForge requires a manual download. Upload the blocked file above to continue.",
      ),
    ).toBeInTheDocument();
  });

  it("renders skipped path notes in a collapsed neutral disclosure instead of a warning banner", async () => {
    const user = userEvent.setup();
    mockApi.inspectModpack.mockResolvedValue({
      ...INSPECTION,
      plan: {
        ...PLAN,
        warnings: [
          "skipped_path:config/fancymenu/README.md",
          "skipped_path:config/fancymenu/assets/bg.png",
        ],
      },
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    const disclosure = await screen.findByTestId("modpack-inspect-files-disclosure");
    expect(disclosure).toBeInTheDocument();
    expect(screen.queryByText("Inspection warnings")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("modpack-inspect-files-toggle"));
    expect(screen.getByRole("tab", { name: "Warnings (2)" })).toBeInTheDocument();
  });

  it("opens operation drawer and shows live progress, current file, and logs in background mode", async () => {
    const user = userEvent.setup();
    useOperationStore.setState({
      operations: {},
      activeDetailsId: null,
      logs: {},
      gapDetectedOperations: {},
    });
    mockApi.inspectModpack.mockResolvedValue(INSPECTION);
    mockApi.installModpack.mockResolvedValue({
      server_id: "srv-p55",
      upgrade_id: "staged-pack-1",
      status: "installing",
      mc_version: "1.21.4",
      loader_id: "fabric",
      loader_version: "0.16.9",
      lec_key: null,
      files_installed: 0,
      base_overrides_count: 0,
      commit_sha: null,
      operation_id: "op-bg-1",
    });
    mockApi.getOperation.mockResolvedValue({
      id: "op-bg-1",
      type: "MODPACK_INSTALL",
      target_type: "server",
      target_id: "srv-p55",
      actor_id: "local-admin",
      status: "RUNNING",
      idempotency_key: null,
      current_step_id: "INSTALL_MODPACK",
      last_event_seq: 1,
      failure_code: null,
      error_message: null,
      cancellation_requested: false,
      timeout_seconds: 600,
      created_at: "2026-01-01T00:00:00Z",
      started_at: "2026-01-01T00:00:00Z",
      finished_at: null,
      elapsed_ms: 1200,
      steps: [
        {
          id: "step-1",
          step_id: "INSTALL_MODPACK",
          sequence: 1,
          status: "IN_PROGRESS",
          progress: 45,
          elapsed_ms: 1200,
          message_key: "operations.steps.install_modpack",
          safe_to_retry: false,
          context: { current_file: "mods/example-mod.jar", total: 2 },
          started_at: "2026-01-01T00:00:00Z",
          completed_at: null,
        },
      ],
      metadata: {},
    });
    useOperationStore
      .getState()
      .appendLog("op-bg-1", "info", "Downloading [1/2]: mods/example-mod.jar");

    const onClose = vi.fn();
    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={onClose} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));
    await screen.findByText("Test Pack 1.0");

    // No "Install in background" checkbox; always submits async_mode: true
    expect(screen.queryByTestId("modpack-async-checkbox")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("confirm-install-modpack-btn"));

    await waitFor(() =>
      expect(mockApi.installModpack).toHaveBeenCalledWith("srv-p55", {
        staged_pack_id: "staged-pack-1",
        build_lec: false,
        async_mode: true,
      }),
    );

    // Stays in the single wizard modal instead of stacking OperationDetailsModal on top
    expect(useOperationStore.getState().activeDetailsId).toBeNull();
    expect(onClose).not.toHaveBeenCalled();

    const progress = await screen.findByTestId("modpack-live-progress");
    expect(progress).toHaveTextContent("RUNNING");
    expect(progress).toHaveTextContent("mods/example-mod.jar");

    // Expand Activity Log
    await user.click(screen.getByTestId("modpack-activity-log-toggle"));
    expect(screen.getByTestId("modpack-live-logs")).toHaveTextContent(
      "Downloading [1/2]: mods/example-mod.jar",
    );
    expect(
      screen.queryByText(/^Modpack installed$/i),
    ).not.toBeInTheDocument();

    // Clicking "Minimize to Background" closes the modal cleanly
    await user.click(screen.getByTestId("minimize-modpack-install-btn"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("closes ModpackInstallWizardModal when OperationDetailsModal opens externally from TopBar", async () => {
    useOperationStore.setState({
      operations: {},
      activeDetailsId: null,
      logs: {},
      gapDetectedOperations: {},
    });
    const onClose = vi.fn();
    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={onClose} />,
    );

    expect(onClose).not.toHaveBeenCalled();
    useOperationStore.getState().openDetails("op-topbar-1");

    await waitFor(() => {
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });

  it("clears the previous error and inbox entry while retrying a failed modpack install", async () => {
    const user = userEvent.setup();
    const failedMessage = "Could not finish downloading mod.jar — the connection timed out or stalled. Try again.";
    useOperationStore.getState().reset();
    mockApi.inspectModpack.mockResolvedValue(INSPECTION);
    mockApi.installModpack.mockResolvedValue({
      server_id: "srv-p55",
      upgrade_id: "staged-pack-1",
      status: "installing",
      mc_version: "1.21.4",
      loader_id: "fabric",
      loader_version: "0.16.9",
      lec_key: null,
      files_installed: 0,
      base_overrides_count: 0,
      commit_sha: null,
      operation_id: "op-bg-fail",
    });
    const terminalOperation = {
      id: "op-bg-fail",
      type: "MODPACK_INSTALL",
      target_type: "server",
      target_id: "srv-p55",
      actor_id: "local-admin",
      status: "FAILED",
      idempotency_key: null,
      current_step_id: "INSTALL_MODPACK",
      last_event_seq: 2,
      failure_code: "INFRASTRUCTURE_ERROR",
      error_message: failedMessage,
      cancellation_requested: false,
      timeout_seconds: 600,
      created_at: "2026-01-01T00:00:00Z",
      started_at: "2026-01-01T00:00:00Z",
      finished_at: "2026-01-01T00:00:10Z",
      elapsed_ms: 10000,
      steps: [],
      metadata: {},
    };
    mockApi.getOperation
      .mockResolvedValueOnce({
        ...terminalOperation,
        status: "RUNNING",
        last_event_seq: 1,
        error_message: null,
        failure_code: null,
        finished_at: null,
      })
      .mockResolvedValue(terminalOperation);

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));
    await screen.findByText("Test Pack 1.0");

    await user.click(screen.getByTestId("confirm-install-modpack-btn"));

    expect(await screen.findByText(failedMessage, {}, { timeout: 3000 })).toBeInTheDocument();
    expect(screen.getByTestId("retry-modpack-install-btn")).toBeEnabled();
    mockApi.installModpack.mockImplementationOnce(() => new Promise(() => {}));
    await user.click(screen.getByTestId("retry-modpack-install-btn"));
    expect(screen.queryByText(failedMessage)).not.toBeInTheDocument();
    expect(screen.getByText("Starting installation…")).toBeInTheDocument();
    expect(useOperationStore.getState().dismissedOperations.has("op-bg-fail")).toBe(true);
  });

  it("hydrates optional toggle from server upgrade settings, shows client-heavy warning banner, and lists skipped override/optional files", async () => {
    const user = userEvent.setup();
    mockApi.getServerP55Settings.mockResolvedValue({
      ...P55_SETTINGS,
      install_optional_server_files: true,
    });
    mockApi.inspectModpack.mockResolvedValue({
      ...INSPECTION,
      plan: {
        ...PLAN,
        skipped_client_files: ["mods/e4mc.jar", "mods/sodium.jar"],
        skipped_client_override_jars: ["mods/override-client.jar"],
        skipped_optional_files: ["mods/opt-server.jar"],
        warnings: ["client_heavy_modpack_detected:35/40"],
      },
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.click(screen.getByTestId("modpack-inspect-options-toggle"));
    const optionalCheckbox = (await screen.findByLabelText(
      /Include Optional Server Mods/i,
    )) as HTMLInputElement;
    await waitFor(() => expect(optionalCheckbox.checked).toBe(true));

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "fo.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    await waitFor(() =>
      expect(mockApi.inspectModpack).toHaveBeenCalledWith(
        "srv-p55",
        expect.any(File),
        expect.objectContaining({ install_optional_server_files: true }),
      ),
    );

    const banner = await screen.findByTestId("client-heavy-modpack-banner");
    expect(banner).toHaveTextContent("Client-side modpack detected");
    expect(banner).toHaveTextContent(
      "35 of 40 mods are client-only and will be skipped",
    );

    await user.click(screen.getByTestId("modpack-inspect-files-toggle"));
    await user.click(screen.getByRole("tab", { name: /Filtered Client-Only/i }));
    expect(screen.getByText("mods/override-client.jar")).toBeInTheDocument();
  });

  it("renders human-readable modpack replacement, runtime change, and world backup warnings without raw prefixes", async () => {
    const user = userEvent.setup();
    mockApi.getServerP55Settings.mockResolvedValueOnce(P55_SETTINGS);
    mockApi.inspectModpack.mockResolvedValueOnce({
      server_id: "srv-p55",
      staged_pack_id: "staged-replace-1",
      source: "modrinth",
      mc_version: "1.21.1",
      loader_id: "neoforge",
      loader_version: "21.1.72",
      has_unresolved_blockers: false,
      plan: {
        ...PLAN,
        mc_version: "1.21.1",
        loader_id: "neoforge",
        loader_version: "21.1.72",
        warnings: [
          "existing_modpack_will_be_replaced:Prominence II v3.0",
          "mc_loader_version_change:fabric 1.21.1 -> neoforge 1.21.1",
          "existing_world_backup_recommended",
        ],
      },
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "pack-b.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    const banner = await screen.findByTestId("modpack-replace-warning");
    expect(banner).toHaveTextContent("Existing mods and configs will be replaced");
    expect(banner).toHaveTextContent("Prominence II v3.0");
    expect(banner).toHaveTextContent("Fabric 1.21.1");
    expect(banner).toHaveTextContent("NeoForge 1.21.1");
    expect(banner).toHaveTextContent("world/");
    expect(banner).toHaveTextContent("backup");

    // Raw structured warning keys must not leak into the UI
    expect(screen.queryByText(/existing_modpack_will_be_replaced:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/mc_loader_version_change:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/existing_world_backup_recommended/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("modpack-skipped-paths-details")).not.toBeInTheDocument();
  });

  it("paginates and filters a 1,130-entry override list while keeping server mods, filtered client items, and warnings distinct", async () => {
    const user = userEvent.setup();
    const overrides = Array.from({ length: 1130 }, (_, i) => ({
      path: `config/pack-${String(i + 1).padStart(4, "0")}.toml`,
      size: 512,
    }));
    const serverMods = Array.from({ length: 82 }, (_, i) => ({
      path: `mods/server-mod-${i + 1}.jar`,
      source: "modrinth" as const,
      download_url: `https://cdn.modrinth.com/data/m${i + 1}.jar`,
      sha1: null,
      sha512: null,
      size: 1_800_000,
      env_client: "optional" as const,
      env_server: "required" as const,
      optional: false,
    }));
    const clientFiltered = Array.from({ length: 49 }, (_, i) => `mods/client-only-${i + 1}.jar`);
    const warnings = Array.from({ length: 44 }, (_, i) => `config_note_${i + 1}: Check config override`);

    mockApi.getServerP55Settings.mockResolvedValueOnce(P55_SETTINGS);
    mockApi.inspectModpack.mockResolvedValueOnce({
      ...INSPECTION,
      plan: {
        ...PLAN,
        version_label: "Create Astral · 星辰冒険 2.1.4-Fix (日本語)",
        files: serverMods,
        overrides,
        skipped_client_files: clientFiltered,
        warnings,
      },
    });

    renderWithProviders(
      <ModpackInstallWizardModal serverId="srv-p55" isOpen onClose={vi.fn()} />,
    );

    await user.upload(
      screen.getByTestId("modpack-file-input"),
      new File(["archive"], "astral.mrpack", { type: "application/zip" }),
    );
    await user.click(screen.getByTestId("inspect-modpack-btn"));

    expect(await screen.findByText(/Create Astral · 星辰冒険 2\.1\.4-Fix \(日本語\)/)).toBeInTheDocument();
    expect(screen.getByText("49")).toBeInTheDocument();
    expect(screen.getByText("44")).toBeInTheDocument();

    await user.click(screen.getByTestId("modpack-inspect-files-toggle"));
    expect(screen.getByRole("tab", { name: "Server Mods (82)" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Filtered Client-Only (49)" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Warnings (44)" })).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /Configs & Overrides \(1130\)/i }));
    expect(screen.getByText("1 / 46")).toBeInTheDocument();
    expect(screen.getByText("config/pack-0001.toml")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("2 / 46")).toBeInTheDocument();
    expect(screen.getByText("config/pack-0026.toml")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Filter filenames"), "pack-1130");
    expect(screen.getByText("config/pack-1130.toml")).toBeInTheDocument();
    expect(screen.queryByText("config/pack-0026.toml")).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Warnings (44)" }));
    expect(screen.getByText(/config_note_1: Check config override/)).toBeInTheDocument();
  });
});

describe("SafeUpgradeWizardModal", () => {
  beforeEach(resetApi);

  it("plans a matrix, excludes a blocker, re-evaluates, and applies in Simple mode", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade
      .mockResolvedValueOnce({ ...UPGRADE_BASE, matrix: BLOCKED_MATRIX, status: "blocked" })
      .mockResolvedValueOnce({ ...UPGRADE_BASE, matrix: CLEAN_MATRIX, status: "planned" });
    mockApi.applyServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "active_pinned",
      health_gate_passed: true,
      pinned_until_confirm: true,
      pre_upgrade_backup_id: "backup-1",
      class_c_snapshot_id: "snapshot-1",
      target_mc: "1.21.4",
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));

    expect(
      await screen.findByTestId("upgrade-compatibility-matrix"),
    ).toBeInTheDocument();
    expect(screen.getByText("No Compatible Build")).toBeInTheDocument();
    expect(screen.getByText("Manual Upload")).toBeInTheDocument();
    expect(
      screen.getByText("Custom (Carried)"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("continue-upgrade-btn")).toBeDisabled();

    await user.click(screen.getByTestId("exclude-entry-mods/BrokenMod.jar"));
    await user.click(screen.getByTestId("exclude-entry-mods/manual.jar"));
    expect(await screen.findByTestId("continue-upgrade-btn")).toBeEnabled();
    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    await waitFor(() =>
      expect(mockApi.planServerUpgrade).toHaveBeenLastCalledWith(
        "srv-p55",
        expect.objectContaining({
          excluded_paths: expect.arrayContaining(["mods/BrokenMod.jar", "mods/manual.jar"]),
        }),
      ),
    );

    expect(
      screen.queryByTestId("prepare-upgrade-test-btn"),
    ).not.toBeInTheDocument();
    const apply = screen.getByTestId("apply-upgrade-live-btn");
    expect(apply).toHaveTextContent("Update srv-p55 to 1.21.4");
    await user.click(apply);

    await waitFor(() =>
      expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "upgrade-1",
        {
          resolved_conflicts: {},
          async_mode: true,
          run_health_gate: true,
        },
      ),
    );
    expect(
      await screen.findByText(
        "Boot Check Passed — Rollback Backup Pinned",
      ),
    ).toBeInTheDocument();
  });

  it("prepares an isolated branch test and applies in Advanced mode", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      mode: "advanced",
      matrix: CLEAN_MATRIX,
      status: "planned",
    });
    mockApi.prepareServerUpgradeTest.mockResolvedValue({
      upgrade: {
        ...UPGRADE_BASE,
        status: "testing",
        upgrade_branch: "upgrade-1.21.4",
        data_template_id: "dt-clone-1",
      },
      runtime: {
        runtime_id: "runtime-1",
        server_id: "srv-p55",
        branch_name: "upgrade-1.21.4",
        commit_sha: "sha-test",
        container_name: "onx-srv-p55-upgrade-test",
        container_id: "container-1",
        port_set: { game_port: 25570, rcon_port: 25575, query_port: 25580 },
        data_template_id: "dt-clone-1",
        allow_public_test_join: false,
        uncommitted_changes_warning: false,
        memory_max_mb: 4096,
        cpu_cores: 4,
      },
    });
    mockApi.applyServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "active_pinned",
      health_gate_passed: true,
      pinned_until_confirm: true,
      target_mc: "1.21.4",
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(await screen.findByTestId("continue-upgrade-btn"));

    await user.click(screen.getByTestId("apply-mode-sandbox"));
    const prepare = screen.getByTestId("prepare-upgrade-test-btn");
    expect(prepare).toHaveTextContent(
      "Test in sandbox",
    );
    await user.click(prepare);

    await waitFor(() =>
      expect(mockApi.prepareServerUpgradeTest).toHaveBeenCalledWith(
        "srv-p55",
        "upgrade-1",
        { resolved_conflicts: {}, start_test: true, async_mode: true },
      ),
    );
    expect(
      await screen.findByText("Branch: upgrade-1.21.4"),
    ).toBeInTheDocument();
    expect(screen.getByText("onx-srv-p55-upgrade-test")).toBeInTheDocument();
    expect(
      screen.getByText("game 25570 · rcon 25575"),
    ).toBeInTheDocument();

    await user.click(screen.getByTestId("apply-mode-direct"));
    await user.click(screen.getByTestId("apply-upgrade-live-btn"));
    await waitFor(() =>
      expect(mockApi.applyServerUpgrade).toHaveBeenCalledTimes(1),
    );
    expect(
      await screen.findByText(
        "Boot Check Passed — Rollback Backup Pinned",
      ),
    ).toBeInTheDocument();
  });

  it("hydrates active run on open, supports Start Fresh, downgrade warning, Keep Current, branch handoff, and Discard Test", async () => {
    const user = userEvent.setup();
    const setBranch = vi.fn();
    const onClose = vi.fn();

    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [],
      active_upgrade: {
        ...UPGRADE_BASE,
        mode: "advanced",
        status: "testing",
        target_mc: "1.21.4",
        upgrade_branch: "upgrade-1.21.4",
        matrix: CLEAN_MATRIX,
      },
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.stopBranchRun.mockResolvedValue({});
    mockApi.destroyBranchRun.mockResolvedValue({});
    mockApi.deleteServerBranch.mockResolvedValue({});

    renderWithProviders(
      <ServerBranchContext.Provider
        value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
          branch: "main",
          setBranch,
          gitBacked: true,
          serverMode: "advanced",
        }}
      >
        <SafeUpgradeWizardModal
          serverId="srv-p55"
          isOpen
          onClose={onClose}
          serverMode="advanced"
          serverType="fabric"
          currentMc="1.21.4"
        />
      </ServerBranchContext.Provider>,
    );

    // 1. Auto-hydrates testing branch step & allows Switch to Branch & Inspect
    const switchBtn = await screen.findByTestId("switch-to-upgrade-branch-btn");
    await user.click(switchBtn);
    expect(setBranch).toHaveBeenCalledWith("upgrade-1.21.4");
    expect(onClose).toHaveBeenCalled();

    // 2. Discard Test stops/destroys runtime & deletes branch, resetting to Step 1
    await user.click(screen.getByTestId("discard-upgrade-test-btn"));
    await waitFor(() => {
      expect(mockApi.stopBranchRun).toHaveBeenCalledWith("srv-p55", "upgrade-1.21.4", {});
      expect(mockApi.destroyBranchRun).toHaveBeenCalledWith("srv-p55", "upgrade-1.21.4", {});
      expect(mockApi.deleteServerBranch).toHaveBeenCalledWith(
        "srv-p55",
        "upgrade-1.21.4",
        { force: true },
      );
    });

    // 3. Downgrade warning shown on Step 1 when target MC < current MC (1.21.4 -> 1.20.4)
    const targetMcInput = await screen.findByLabelText("Target Minecraft");
    await user.clear(targetMcInput);
    await user.type(targetMcInput, "1.20.4");
    expect(await screen.findByTestId("downgrade-advisory-banner")).toBeInTheDocument();

    // 4. Keep Current toggle sends keep_paths in planServerUpgrade
    mockApi.planServerUpgrade
      .mockResolvedValueOnce({ ...UPGRADE_BASE, matrix: BLOCKED_MATRIX, status: "blocked" })
      .mockResolvedValueOnce({
        ...UPGRADE_BASE,
        matrix: { ...CLEAN_MATRIX, kept_paths: ["mods/BrokenMod.jar"] },
        status: "planned",
      });
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(screen.getByTestId("keep-entry-mods/BrokenMod.jar"));
    await user.click(screen.getByTestId("exclude-entry-mods/manual.jar"));
    await user.click(screen.getByTestId("continue-upgrade-btn"));
    await waitFor(() =>
      expect(mockApi.planServerUpgrade).toHaveBeenLastCalledWith(
        "srv-p55",
        expect.objectContaining({
          keep_paths: ["mods/BrokenMod.jar"],
        }),
      ),
    );

    // 5. Navigating Back from Step 3 -> Step 2 -> Step 1 returns cleanly to Step 1
    await user.click(await screen.findByRole("button", { name: "Back to Matrix" }));
    await user.click(await screen.findByRole("button", { name: "Back" }));
    expect(screen.getByTestId("plan-upgrade-btn")).toBeInTheDocument();
    expect(screen.getByTestId("plan-upgrade-btn")).toHaveTextContent("Check Compatibility");
    expect(
      screen.queryByRole("button", { name: /Run Compatibility Matrix/i }),
    ).not.toBeInTheDocument();
  });

  it("exposes disabled .jar.disabled entries, 0 add-on blockers, and keeps downgrade warning only while target < current across rechecks", async () => {
    const user = userEvent.setup();
    const disabledMatrix = {
      ...CLEAN_MATRIX,
      entries: [
        ...CLEAN_MATRIX.entries,
        {
          ...CLEAN_MATRIX.entries[0],
          path: "plugins/OptionalTool.jar.disabled",
          status: "compatible" as const,
        },
      ],
    };
    mockApi.planServerUpgrade
      .mockResolvedValueOnce({
        ...UPGRADE_BASE,
        source_mc: "1.21.4",
        target_mc: "1.20.4",
        status: "planned",
        matrix: disabledMatrix,
      })
      .mockResolvedValueOnce({
        ...UPGRADE_BASE,
        source_mc: "1.21.4",
        target_mc: "1.20.4",
        status: "planned",
        matrix: disabledMatrix,
      });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.20.4");
    expect(await screen.findByTestId("downgrade-advisory-banner")).toBeInTheDocument();

    await user.click(screen.getByTestId("plan-upgrade-btn"));
    expect(await screen.findByTestId("upgrade-compatibility-matrix")).toBeInTheDocument();
    expect(screen.getByText(/0 add-on blockers/)).toBeInTheDocument();
    expect(screen.getByText("plugins/OptionalTool.jar.disabled")).toBeInTheDocument();
    expect(screen.getByText("Disabled")).toBeInTheDocument();
    expect(screen.queryByTestId("downgrade-advisory-banner")).not.toBeInTheDocument();

    // Moving back and choosing an upgrade target clears the downgrade warning
    await user.click(screen.getByRole("button", { name: "Back" }));
    const targetAfterBack = await screen.findByLabelText("Target Minecraft");
    await user.clear(targetAfterBack);
    await user.type(targetAfterBack, "1.21.5");
    expect(screen.queryByTestId("downgrade-advisory-banner")).not.toBeInTheDocument();
  });

  it("resolves a manual_download_required blocker via upload", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      matrix: BLOCKED_MATRIX,
      status: "awaiting_manual_uploads",
    });
    mockApi.resolveUpgradeManualUpload.mockResolvedValue({
      ...UPGRADE_BASE,
      status: "planned",
      matrix: CLEAN_MATRIX,
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");

    await user.upload(
      screen.getByTestId("upgrade-manual-upload-77"),
      new File(["manual"], "manual.jar", { type: "application/java-archive" }),
    );
    await waitFor(() =>
      expect(mockApi.resolveUpgradeManualUpload).toHaveBeenCalledWith(
        "srv-p55",
        "upgrade-1",
        expect.any(File),
        { file_id: 77, path: "mods/manual.jar" },
      ),
    );
    expect(await screen.findByTestId("continue-upgrade-btn")).toBeEnabled();
  });

  it("renders the automatic rollback alert without Triad jargon on 502 HEALTH_GATE_FAILED", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      matrix: CLEAN_MATRIX,
      status: "planned",
    });
    mockApi.applyServerUpgrade.mockRejectedValue(
      new ApiError(
        502,
        "HEALTH_GATE_FAILED",
        "Health gate failed after 4 steps; automatic rollback restored the server",
      ),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    await user.click(screen.getByTestId("apply-upgrade-live-btn"));

    const alert = await screen.findByTestId("upgrade-auto-rollback-alert");
    expect(alert).toBeInTheDocument();
    expect(alert).toHaveTextContent(
      /Boot Check failed — server restored/i,
    );
    expect(alert).not.toHaveTextContent(/Triad/i);
    expect(screen.getByText(/HEALTH_GATE_FAILED/)).toBeInTheDocument();
  });

  it("does not render Test Boot Failed banner for discarded or legacy operator-discarded plans", async () => {
    window.localStorage.clear();
    const cases: Array<Partial<ServerUpgradeResponse>> = [
      {
        id: "upg-legacy-discarded-null-code",
        status: "rolled_back",
        error_code: null,
        error_message: "operator discarded upgrade plan",
      },
      {
        id: "upg-legacy-discarded-health-gate-code",
        status: "rolled_back",
        error_code: "HEALTH_GATE_FAILED",
        error_message: "operator discarded upgrade plan",
      },
      {
        id: "upg-new-cancelled-discarded",
        status: "cancelled",
        error_code: "OPERATOR_DISCARDED",
        error_message: "operator discarded upgrade plan",
      },
    ];

    for (const override of cases) {
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-p55",
        items: [
          {
            ...UPGRADE_BASE,
            ...override,
          },
        ],
        active_upgrade: null,
        banner_active: false,
        reminder_72h_overdue: false,
      });

      const view = renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-p55"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="purpur"
          currentMc="1.21.4"
        />,
      );

      await waitFor(() =>
        expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"),
      );
      expect(
        screen.queryByTestId("upgrade-auto-rollback-alert"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText(/Test Boot Failed/i),
      ).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it("persists Dismiss for a real Boot Check failure across details close/reopen but shows a newer failure", async () => {
    window.localStorage.clear();
    const user = userEvent.setup();
    const firstFailure: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-real-fail-1",
      status: "rolled_back",
      error_code: "HEALTH_GATE_FAILED",
      error_message: "Health check timed out on port 25565",
      updated_at: new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString(),
    };

    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [firstFailure],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });

    const firstOpen = renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );

    const alert = await screen.findByTestId("upgrade-auto-rollback-alert");
    expect(alert).toHaveTextContent(
      /Boot Check failed — server restored/i,
    );
    expect(alert).not.toHaveTextContent(/Triad/i);

    await user.click(screen.getByTestId("outcome-dismiss-btn"));
    expect(
      screen.queryByTestId("upgrade-auto-rollback-alert"),
    ).not.toBeInTheDocument();
    firstOpen.unmount();

    // Reopen drawer with the same dismissed failure -> stays hidden
    const secondOpen = renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );
    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"),
    );
    expect(
      screen.queryByTestId("upgrade-auto-rollback-alert"),
    ).not.toBeInTheDocument();
    secondOpen.unmount();

    // A brand-new failure with a newer jobId should appear
    const newerFailure: ServerUpgradeResponse = {
      ...firstFailure,
      id: "upg-real-fail-2",
      error_message: "Server crashed on startup",
      updated_at: new Date(Date.now() - 60 * 60 * 1000).toISOString(),
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [newerFailure],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );
    const newerAlert = await screen.findByTestId("upgrade-auto-rollback-alert");
    expect(newerAlert).toHaveTextContent(/Server crashed on startup/);
  });
});

describe("UpgradePinnedBanner", () => {
  beforeEach(() => {
    resetApi();
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  const activeUpgrade: ServerUpgradeResponse = {
    ...UPGRADE_BASE,
    status: "active_pinned",
    pinned_until_confirm: true,
    health_gate_passed: true,
    reminder_72h_overdue: true,
    pre_upgrade_backup_id: "backup-pinned-1",
    class_c_snapshot_id: "snapshot-pinned-1",
  };

  const activeList: ServerUpgradeListResponse = {
    server_id: "srv-p55",
    items: [activeUpgrade],
    active_upgrade: activeUpgrade,
    banner_active: true,
    reminder_72h_overdue: true,
  };

  it("renders the pinned banner with target and 72h overdue badge", async () => {
    mockApi.listServerUpgrades.mockResolvedValue(activeList);

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    expect(await screen.findByTestId("upgrade-pinned-banner")).toBeInTheDocument();
    expect(
      screen.getByText("Upgrade Active — Pre-Upgrade Rollback Snapshot is Pinned"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/MC 1.21.4 \(fabric 0.16.9\)/),
    ).toBeInTheDocument();
    expect(screen.getByText("backup-pinned-1")).toBeInTheDocument();
    expect(screen.getByText("snapshot-pinned-1")).toBeInTheDocument();
    expect(screen.getByTestId("upgrade-72h-overdue-badge")).toHaveTextContent(
      /Pinned > 72h/,
    );
  });

  it("confirms the upgrade and unpins the rollback backup", async () => {
    const user = userEvent.setup();
    mockApi.listServerUpgrades.mockResolvedValue(activeList);
    mockApi.confirmServerUpgrade.mockResolvedValue({
      ...activeUpgrade,
      status: "confirmed",
      pinned_until_confirm: false,
      reminder_72h_overdue: false,
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    await screen.findByTestId("upgrade-pinned-banner");
    await user.click(screen.getByTestId("banner-confirm-upgrade-btn"));
    await waitFor(() =>
      expect(mockApi.confirmServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "upgrade-1",
      ),
    );
  });

  it("performs an emergency rollback with an operator reason", async () => {
    const user = userEvent.setup();
    mockApi.listServerUpgrades.mockResolvedValue(activeList);
    mockApi.rollbackServerUpgrade.mockResolvedValue({
      ...activeUpgrade,
      status: "rolled_back",
      rolled_back_at: "2026-01-02T00:00:00Z",
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    await screen.findByTestId("upgrade-pinned-banner");
    await user.click(screen.getByTestId("banner-emergency-rollback-btn"));
    expect(
      screen.getByText(/will be restored/i),
    ).toBeInTheDocument();
    await user.click(screen.getByTestId("confirm-emergency-rollback-btn"));

    await waitFor(() =>
      expect(mockApi.rollbackServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "upgrade-1",
        { reason: "operator emergency rollback" },
      ),
    );
  });

  it("renders Resume and branch switcher actions for active non-pinned runs", async () => {
    const user = userEvent.setup();
    const setBranch = vi.fn();
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [],
      active_upgrade: {
        ...UPGRADE_BASE,
        status: "testing",
        mode: "advanced",
        upgrade_branch: "upgrade-1.21.4",
      },
      banner_active: false,
      reminder_72h_overdue: false,
    });

    const { rerender } = renderWithProviders(
      <ServerBranchContext.Provider
        value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
          branch: "main",
          setBranch,
          gitBacked: true,
          serverMode: "advanced",
        }}
      >
        <UpgradePinnedBanner serverId="srv-p55" />
      </ServerBranchContext.Provider>,
    );

    expect(await screen.findByText("Change Version in Progress")).toBeInTheDocument();
    expect(screen.getByTestId("banner-resume-upgrade-btn")).toHaveTextContent("Resume");
    await user.click(screen.getByTestId("banner-switch-branch-btn"));
    expect(setBranch).toHaveBeenCalledWith("upgrade-1.21.4");

    rerender(
      <QueryClientProvider client={makeClient()}>
        <MemoryRouter>
          <ServerBranchContext.Provider
            value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
              branch: "upgrade-1.21.4",
              setBranch,
              gitBacked: true,
              serverMode: "advanced",
            }}
          >
            <UpgradePinnedBanner serverId="srv-p55" />
          </ServerBranchContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const backBtn = await screen.findByTestId("banner-back-to-main-btn");
    await user.click(backBtn);
    expect(setBranch).toHaveBeenCalledWith("main");
  });

  it("supports direct Apply to Live and Discard actions right on the staging/testing banner", async () => {
    const user = userEvent.setup();
    const setBranch = vi.fn();
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [],
      active_upgrade: {
        ...UPGRADE_BASE,
        id: "upg-live-test",
        status: "testing",
        mode: "advanced",
        upgrade_branch: "upgrade-1.21.4",
      },
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.applyServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      id: "upg-live-test",
      status: "active_pinned",
      pinned_until_confirm: true,
    });
    mockApi.rollbackServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      id: "upg-live-test",
      status: "rolled_back",
    });

    renderWithProviders(
      <ServerBranchContext.Provider
        value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
          branch: "upgrade-1.21.4",
          setBranch,
          gitBacked: true,
          serverMode: "advanced",
        }}
      >
        <UpgradePinnedBanner serverId="srv-p55" />
      </ServerBranchContext.Provider>,
    );

    expect(
      await screen.findByText(/Test container running on upgrade-1\.21\.4/i),
    ).toBeInTheDocument();

    // Direct Apply to Live confirmation flow
    await user.click(screen.getByTestId("banner-apply-live-btn"));
    await user.click(screen.getByTestId("confirm-banner-apply-live-btn"));
    await waitFor(() =>
      expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "upg-live-test",
        { resolved_conflicts: {}, async_mode: true },
      ),
    );
    expect(setBranch).toHaveBeenCalledWith("main");

    // Discard swaps the right-side action slot in place with no expanded box.
    await user.click(screen.getByTestId("banner-discard-upgrade-btn"));
    expect(screen.getByText("Discard plan?")).toBeInTheDocument();
    expect(screen.getByTestId("confirm-discard-upgrade-btn")).toHaveTextContent(
      "Confirm Discard",
    );
    expect(
      screen.queryByTestId("banner-discard-upgrade-btn"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Discard" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Abandon this version change plan/i),
    ).not.toBeInTheDocument();

    // Cancel restores the original actions in place.
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(
      screen.queryByTestId("confirm-discard-upgrade-btn"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("banner-discard-upgrade-btn")).toHaveTextContent(
      "Discard",
    );

    // Confirm performs the cleanup and abandons the upgrade row.
    await user.click(screen.getByTestId("banner-discard-upgrade-btn"));
    await user.click(screen.getByTestId("confirm-discard-upgrade-btn"));
    await waitFor(() =>
      expect(mockApi.rollbackServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "upg-live-test",
        { reason: "operator discarded upgrade plan" },
      ),
    );
  });
});

describe("SafeUpgradeWizardModal — Purpur default & inline error surfacing", () => {
  beforeEach(resetApi);

  it("defaults purpur servers to purpur and shows a loader-switch note when switching to paper", async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="purpur"
        currentMc="1.21.11"
      />,
    );

    const loaderSelect = screen.getByLabelText("Target Loader") as HTMLSelectElement;
    expect(loaderSelect.value).toBe("purpur");
    expect(screen.queryByTestId("loader-switch-note")).not.toBeInTheDocument();

    await user.selectOptions(loaderSelect, "paper");
    expect(screen.getByTestId("loader-switch-note")).toHaveTextContent(
      /Switching loader: Purpur → Paper/i,
    );
  });

  it("surfaces persistent inline errors with recovery hints on Prepare Test and Apply failures", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      mode: "advanced",
      target_loader_id: "purpur",
      target_loader_version: "latest",
      matrix: CLEAN_MATRIX,
      status: "planned",
    });
    mockApi.prepareServerUpgradeTest.mockRejectedValue(
      new ApiError(409, "CONFLICT", "No changes to commit"),
    );
    mockApi.applyServerUpgrade.mockRejectedValue(
      new ApiError(500, "INTERNAL_ERROR", "Purpur build download failed"),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );

    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(await screen.findByTestId("continue-upgrade-btn"));

    await user.click(screen.getByTestId("apply-mode-sandbox"));
    await user.click(screen.getByTestId("prepare-upgrade-test-btn"));
    const prepareBanner = await screen.findByTestId("upgrade-error-banner");
    expect(prepareBanner).toHaveTextContent("No changes to commit");
    expect(prepareBanner).toHaveTextContent(/fresh plan/i);

    await user.click(screen.getByTestId("apply-mode-direct"));
    await user.click(screen.getByTestId("apply-upgrade-live-btn"));
    const banners = await screen.findAllByTestId("upgrade-error-banner");
    expect(
      banners.some((b) =>
        b.textContent?.includes("Purpur build download failed"),
      ),
    ).toBe(true);
  });

  it("shows accurate confirmation recovery guidance (not config-conflict text) for retained .prev errors", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      mode: "simple",
      target_loader_id: "purpur",
      target_loader_version: "latest",
      matrix: CLEAN_MATRIX,
      status: "planned",
    });
    mockApi.applyServerUpgrade.mockRejectedValue(
      new ApiError(
        409,
        "CONFLICT",
        "A previous update snapshot is still awaiting confirmation. Confirm the previous update, then try again.",
      ),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.11"
      />,
    );

    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    await user.click(screen.getByTestId("apply-upgrade-live-btn"));

    const banner = await screen.findByTestId("upgrade-error-banner");
    expect(banner).toHaveTextContent(
      "A previous update snapshot is still awaiting confirmation.",
    );
    expect(banner).toHaveTextContent(/Confirm or roll back the previous version change/i);
    expect(banner).not.toHaveTextContent(/conflicting config files/i);
  });

  it("renders as a non-blocking docked side panel, defaults async apply to true, and shows inline confirm/rollback buttons when pinned", async () => {
    const user = userEvent.setup();
    const pinnedUpgrade: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "pinned-prev-1",
      status: "active_pinned",
      pinned_until_confirm: true,
    };
    const currentPlan: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "current-plan-1",
      mode: "simple",
      target_loader_id: "purpur",
      target_loader_version: "latest",
      matrix: CLEAN_MATRIX,
      status: "planned",
    };

    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [currentPlan, pinnedUpgrade],
      active_upgrade: currentPlan,
      banner_active: true,
      reminder_72h_overdue: false,
    });
    mockApi.planServerUpgrade.mockResolvedValue(currentPlan);
    mockApi.applyServerUpgrade.mockRejectedValue(
      new ApiError(
        409,
        "CONFLICT",
        "A previous update snapshot is still awaiting confirmation. Confirm the previous update, then try again.",
      ),
    );
    mockApi.confirmServerUpgrade.mockResolvedValue({
      ...pinnedUpgrade,
      status: "confirmed",
      pinned_until_confirm: false,
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.11"
      />,
    );

    const modal = await screen.findByTestId("change-version-modal");
    expect(modal).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    expect(screen.queryByTestId("upgrade-async-checkbox")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("apply-upgrade-live-btn"));

    const confirmPrevBtn = await screen.findByTestId(
      "inline-confirm-prev-upgrade-btn",
    );
    expect(confirmPrevBtn).toHaveTextContent("Confirm Previous Update & Retry");
    expect(
      screen.getByTestId("inline-rollback-prev-upgrade-btn"),
    ).toBeInTheDocument();
    await user.click(confirmPrevBtn);
    await waitFor(() =>
      expect(mockApi.confirmServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "pinned-prev-1",
      ),
    );
  });

  it("surfaces SERVER_UPGRADE active operation conflict with View Live Progress handoff", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    useOperationStore.setState({ activeDetailsId: null, operations: {} });

    const currentPlan: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "plan-conflict-1",
      mode: "simple",
      status: "planned",
      target_mc: "1.21.11",
      target_loader_id: "purpur",
      target_loader_version: "latest",
      matrix: CLEAN_MATRIX,
    };

    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [currentPlan],
      active_upgrade: currentPlan,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.applyServerUpgrade.mockRejectedValue(
      new ApiError(
        409,
        "OPERATION_CONCURRENCY_CONFLICT",
        "Mutating operation 'SERVER_UPGRADE' is already active on server 'srv-p55'",
        { operation_id: "op-live-conflict-1", active_operation_type: "SERVER_UPGRADE" },
      ),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={onClose}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.11"
      />,
    );

    await screen.findByTestId("change-version-modal");

    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    await user.click(screen.getByTestId("apply-upgrade-live-btn"));

    const banner = await screen.findByTestId("upgrade-error-banner");
    expect(banner).toHaveTextContent(
      "A version change is already running in the background for this server.",
    );
    expect(banner).not.toHaveTextContent("Resolve the conflicting config files above");

    const viewBtn = await screen.findByTestId("view-conflict-operation-btn");
    await user.click(viewBtn);
    expect(useOperationStore.getState().activeDetailsId).toBe("op-live-conflict-1");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("prevents double-click during apply, renders live step progress, and hands off on View Live Logs", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    useOperationStore.setState({ activeDetailsId: null, operations: {} });

    const currentPlan: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "plan-bg-1",
      mode: "simple",
      status: "planned",
      target_mc: "1.21.11",
      target_loader_id: "purpur",
      target_loader_version: "latest",
      matrix: CLEAN_MATRIX,
    };

    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [currentPlan],
      active_upgrade: currentPlan,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    let resolveApply!: (val: ServerUpgradeResponse) => void;
    mockApi.applyServerUpgrade.mockImplementation(
      () =>
        new Promise<ServerUpgradeResponse>((res) => {
          resolveApply = res;
        }),
    );
    mockApi.getOperation.mockResolvedValue({
      id: "op-bg-123",
      type: "SERVER_UPGRADE",
      target_type: "server",
      target_id: "srv-p55",
      actor_id: "usr-1",
      status: "RUNNING",
      idempotency_key: null,
      current_step_id: "STAGE_FILES",
      last_event_seq: 2,
      failure_code: null,
      error_message: null,
      cancellation_requested: false,
      timeout_seconds: 1800,
      created_at: "2026-11-25T11:35:00Z",
      started_at: "2026-11-25T11:35:01Z",
      finished_at: null,
      elapsed_ms: 12300,
      steps: [
        {
          id: "s1",
          step_id: "PREPARE_AND_DOWNLOAD",
          sequence: 1,
          status: "COMPLETED",
          progress: 1,
          elapsed_ms: 2100,
          message_key: "Preparing backup & downloading target artifacts",
          safe_to_retry: false,
          context: {},
          started_at: "2026-11-25T11:35:01Z",
          completed_at: "2026-11-25T11:35:03Z",
        },
        {
          id: "s2",
          step_id: "STAGE_FILES",
          sequence: 2,
          status: "IN_PROGRESS",
          progress: 0.5,
          elapsed_ms: 10200,
          message_key: "Staging new server core, plugins & configs",
          safe_to_retry: false,
          context: {},
          started_at: "2026-11-25T11:35:03Z",
          completed_at: null,
        },
      ],
      metadata: {},
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={onClose}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.11"
      />,
    );

    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    const applyBtn = screen.getByTestId("apply-upgrade-live-btn");
    await user.click(applyBtn);
    expect(applyBtn).toBeDisabled();
    // Second click must not trigger duplicate apply calls
    await user.click(applyBtn);
    expect(mockApi.applyServerUpgrade).toHaveBeenCalledTimes(1);

    resolveApply({
      ...currentPlan,
      status: "applying",
      operation_id: "op-bg-123",
    });

    const liveCard = await screen.findByTestId("upgrade-live-progress-card");
    expect(liveCard).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByTestId("operation-step-STAGE_FILES")).toHaveAttribute(
        "data-status",
        "IN_PROGRESS",
      );
    });

    await user.click(await screen.findByTestId("open-operation-details-btn"));
    expect(useOperationStore.getState().activeDetailsId).toBe("op-bg-123");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps rolled-back outcome summary visible inside Change Version and UpgradePinnedBanner instead of vanishing silently", async () => {
    const rolledBackUpgrade: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-rb-outcome-1",
      mode: "simple",
      status: "rolled_back",
      source_mc: "1.21.4",
      source_loader_id: "purpur",
      target_mc: "1.21.11",
      target_loader_id: "purpur",
      error_code: "nbt_data_version",
      error_message:
        "Test Boot (nbt_data_version) failed: expected >= 4671 for MC 1.21.11. Automatically rolled back to purpur 1.21.4.",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    };

    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [rolledBackUpgrade],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });

    renderWithProviders(
      <>
        <UpgradePinnedBanner serverId="srv-p55" />
        <SafeUpgradeWizardModal
          serverId="srv-p55"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="purpur"
          currentMc="1.21.4"
        />
      </>,
    );

    const outcomeBanner = await screen.findByTestId("upgrade-outcome-banner");
    expect(outcomeBanner).toHaveTextContent("Rolled Back Automatically");
    expect(outcomeBanner).toHaveTextContent(/nbt_data_version/);
    expect(outcomeBanner).toHaveTextContent(/restored to purpur 1\.21\.4 safely/i);
    expect(screen.getByTestId("outcome-banner-dismiss-btn")).toBeInTheDocument();
    expect(screen.getByTestId("outcome-banner-retry-btn")).toBeInTheDocument();

    const alertCard = await screen.findByTestId("upgrade-auto-rollback-alert");
    expect(alertCard).toHaveTextContent("Rolled Back Automatically");
    expect(alertCard).toHaveTextContent(/nbt_data_version/);
    expect(screen.getByTestId("outcome-dismiss-btn")).toBeInTheDocument();
    expect(screen.getByTestId("outcome-try-again-btn")).toBeInTheDocument();
  });

  it("does not render the red rollback banner for an operator-discarded plan", async () => {
    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-operator-discarded",
          error_message: "operator discarded upgrade plan",
        }),
      ),
    );

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"),
    );
    await waitFor(() => {
      expect(
        screen.queryByTestId("upgrade-outcome-banner"),
      ).not.toBeInTheDocument();
    });
    expect(
      screen.queryByText(/Rolled Back Automatically/),
    ).not.toBeInTheDocument();
  });

  it("persists Dismiss for a genuine rollback across remounts via localStorage", async () => {
    const user = userEvent.setup();
    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(rolledBackOutcome({ id: "upg-dismiss-persist" })),
    );

    const first = renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    await screen.findByTestId("upgrade-outcome-banner");
    await user.click(screen.getByTestId("outcome-banner-dismiss-btn"));

    expect(
      screen.queryByTestId("upgrade-outcome-banner"),
    ).not.toBeInTheDocument();
    expect(
      JSON.parse(
        window.localStorage.getItem("onx_dismissed_upgrade_outcomes_v1") ?? "[]",
      ),
    ).toContain("upg-dismiss-persist");

    first.unmount();

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledTimes(2),
    );
    expect(
      screen.queryByTestId("upgrade-outcome-banner"),
    ).not.toBeInTheDocument();
  });

  it("auto-hides terminal outcome banners older than 24h while keeping recent ones visible", async () => {
    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-stale-outcome",
          updated_at: new Date(
            Date.now() - 25 * 60 * 60 * 1000,
          ).toISOString(),
        }),
      ),
    );

    const stale = renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledTimes(1),
    );
    await waitFor(() => {
      expect(
        screen.queryByTestId("upgrade-outcome-banner"),
      ).not.toBeInTheDocument();
    });
    stale.unmount();

    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-recent-outcome",
          updated_at: new Date(
            Date.now() - 60 * 60 * 1000,
          ).toISOString(),
        }),
      ),
    );

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    expect(await screen.findByTestId("upgrade-outcome-banner")).toHaveTextContent(
      "Rolled Back Automatically",
    );
  });

  it("hides terminal outcome banners with missing or unparseable timestamps", async () => {
    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-no-timestamp-outcome",
          updated_at: "",
          created_at: "",
        }),
      ),
    );

    const view = renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"),
    );
    await waitFor(() => {
      expect(
        screen.queryByTestId("upgrade-outcome-banner"),
      ).not.toBeInTheDocument();
    });
    view.unmount();

    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-bad-timestamp-outcome",
          updated_at: "not-a-date",
          created_at: "also-not-a-date",
        }),
      ),
    );
    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    await waitFor(() => {
      expect(
        screen.queryByTestId("upgrade-outcome-banner"),
      ).not.toBeInTheDocument();
    });
  });

  it("suppresses a stale rolled-back banner after a newer confirmed upgrade", async () => {
    const failedOutcome = rolledBackOutcome({
      id: "upg-failed-before-deploy",
      updated_at: new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString(),
    });
    const confirmedUpgrade: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-confirmed-after-deploy",
      status: "confirmed",
      error_code: null,
      error_message: null,
      updated_at: new Date(Date.now() - 60 * 60 * 1000).toISOString(),
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [failedOutcome, confirmedUpgrade],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);
    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"),
    );
    expect(screen.queryByTestId("upgrade-outcome-banner")).not.toBeInTheDocument();
    expect(screen.queryByText(/Rolled Back Automatically/)).not.toBeInTheDocument();
  });

  it("does not resume a stale rolled-back outcome in the wizard step 4", async () => {
    window.localStorage.clear();
    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-stale-wizard-outcome",
          updated_at: new Date(Date.now() - 25 * 60 * 60 * 1000).toISOString(),
        }),
      ),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );

    await waitFor(() =>
      expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"),
    );
    expect(
      screen.queryByTestId("upgrade-auto-rollback-alert"),
    ).not.toBeInTheDocument();
  });

  it("renders the rollback message without inventing a failure code", async () => {
    window.localStorage.clear();
    mockApi.listServerUpgrades.mockResolvedValue(
      outcomeList(
        rolledBackOutcome({
          id: "upg-no-code-outcome",
          error_code: null,
          error_message: "Custom boot failure detail for players",
        }),
      ),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );

    const alert = await screen.findByTestId("upgrade-auto-rollback-alert");
    expect(alert).toHaveTextContent("Custom boot failure detail for players");
    expect(alert).not.toHaveTextContent(/HEALTH_GATE_FAILED/);
  });

  it("invalidates upgrades, server detail, and branches when applying operation finishes in UpgradePinnedBanner", async () => {
    const applyingUpgrade: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-applying-sync-1",
      mode: "simple",
      status: "applying",
      operation_id: "op-sync-finish-1",
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [applyingUpgrade],
      active_upgrade: applyingUpgrade,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.getOperation.mockResolvedValue({
      id: "op-sync-finish-1",
      type: "SERVER_UPGRADE",
      target_type: "server",
      target_id: "srv-p55",
      actor_id: "local-admin",
      status: "COMPLETED",
      idempotency_key: null,
      current_step_id: "FINALIZE",
      last_event_seq: 6,
      failure_code: null,
      error_message: null,
      cancellation_requested: false,
      timeout_seconds: 600,
      created_at: "2026-11-25T12:00:00Z",
      started_at: "2026-11-25T12:00:00Z",
      finished_at: "2026-11-25T12:00:10Z",
      elapsed_ms: 10000,
      steps: [],
      metadata: {},
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    await waitFor(() => {
      expect(mockApi.getOperation).toHaveBeenCalledWith("op-sync-finish-1");
    });
    await waitFor(() => {
      expect(mockApi.listServerUpgrades.mock.calls.length).toBeGreaterThanOrEqual(2);
    });
  });

  it("auto-enables External Network Verification when public exposure is active and forwards verify_public_network", async () => {
    const user = userEvent.setup();
    const plannedUpgrade: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-net-1",
      mode: "simple",
      status: "planned",
      target_mc: "1.21.11",
      target_loader_id: "purpur",
      target_loader_version: "latest",
      matrix: CLEAN_MATRIX,
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [plannedUpgrade],
      active_upgrade: plannedUpgrade,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.getServerExposure.mockResolvedValue({
      server_id: "srv-p55",
      branch_name: "main",
      method: "playit",
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      targets: [
        {
          id: "t1",
          service_type: "java",
          protocol: "tcp",
          local_port: 25565,
          public_address: "demo.joinmc.link:25565",
          status: "ACTIVE",
        },
      ],
    });
    mockApi.applyServerUpgrade.mockResolvedValue({
      ...plannedUpgrade,
      status: "active_pinned",
      pinned_until_confirm: true,
      health_gate_passed: true,
      matrix: {
        ...CLEAN_MATRIX,
        health_gate_checks: [
          { id: "startup_log", label: "Container Boot & Ready Signal", status: "passed", detail: "Done in 18.2s" },
          { id: "local_slp", label: "Local Server Ping (SLP)", status: "passed", detail: "Purpur 1.21.11 · 4ms" },
          { id: "rcon_flush", label: "RCON World Flush", status: "skipped", detail: "RCON disabled in server.properties" },
          { id: "world_nbt", label: "World Save Integrity (NBT)", status: "passed", detail: "DataVersion 4671" },
          { id: "network_reachability", label: "Public Network / Tunnel Probe", status: "warned", detail: "Local server 1.21.11 is healthy, but public address demo.joinmc.link:25565 was unreachable after 3 attempts" },
        ],
        health_gate_warnings: [
          "Local server 1.21.11 is healthy, but public address demo.joinmc.link:25565 was unreachable after 3 attempts",
        ],
      },
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="simple"
        serverType="purpur"
        currentMc="1.21.4"
      />,
    );

    // Open collapsed Advanced Options on Step 2 to inspect External Network Verification
    await user.click(await screen.findByTestId("upgrade-step2-advanced-options-toggle"));
    const toggle = (await screen.findByTestId(
      "verify-public-network-toggle",
    )) as HTMLInputElement;
    await waitFor(() => expect(toggle.checked).toBe(true));
    expect(screen.getByTestId("external-network-active-pill")).toHaveTextContent(
      "playit",
    );

    await user.click(await screen.findByTestId("continue-upgrade-btn"));
    await user.click(screen.getByTestId("apply-upgrade-live-btn"));

    await waitFor(() =>
      expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith(
        "srv-p55",
        "upg-net-1",
        {
          resolved_conflicts: {},
          async_mode: true,
          run_health_gate: true,
          verify_public_network: true,
        },
      ),
    );

    expect(
      await screen.findByTestId("wizard-health-warning-banner"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("health-gate-checklist")).toBeInTheDocument();
    expect(
      screen.getByTestId("health-gate-check-network_reachability"),
    ).toHaveAttribute("data-status", "warned");
    expect(screen.getByTestId("confirm-upgrade-unpin-btn")).toBeInTheDocument();
    expect(screen.getByTestId("wizard-rollback-pinned-btn")).toBeInTheDocument();
  });

  it("renders public network warning cleanly in UpgradePinnedBanner when active_pinned has warnings", async () => {
    const warnedPinned: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-warn-banner-1",
      mode: "simple",
      status: "active_pinned",
      pinned_until_confirm: true,
      health_gate_passed: true,
      target_mc: "1.21.11",
      matrix: {
        ...CLEAN_MATRIX,
        health_gate_warnings: [
          "Local server 1.21.11 is healthy, but public address demo.joinmc.link:25565 was unreachable after 3 attempts",
        ],
      },
    };
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [warnedPinned],
      active_upgrade: warnedPinned,
      banner_active: true,
      reminder_72h_overdue: false,
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    expect(
      await screen.findByTestId("banner-network-warning-pill"),
    ).toHaveTextContent("Public Network Warning");
    expect(screen.getByTestId("banner-health-warning")).toHaveTextContent(
      "demo.joinmc.link:25565",
    );
    expect(screen.getByTestId("banner-confirm-upgrade-btn")).toBeInTheDocument();
    expect(
      screen.getByTestId("banner-emergency-rollback-btn"),
    ).toBeInTheDocument();
  });

  it("discards a planned banner, clears cache on success, and surfaces API errors on failure", async () => {
    const user = userEvent.setup();
    const plannedUpgrade: ServerUpgradeResponse = {
      ...UPGRADE_BASE,
      id: "upg-planned-discard-1",
      status: "planned",
      pinned_until_confirm: false,
      upgrade_branch: null,
    };

    // 1. Failure path: API error is surfaced and banner remains visible
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [plannedUpgrade],
      active_upgrade: plannedUpgrade,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.rollbackServerUpgrade.mockRejectedValueOnce(
      new Error("Upgrade discard failed on server"),
    );

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    await user.click(await screen.findByTestId("banner-discard-upgrade-btn"));
    await user.click(await screen.findByTestId("confirm-discard-upgrade-btn"));

    expect(await screen.findByTestId("banner-action-error")).toHaveTextContent(
      "Upgrade discard failed on server",
    );
    expect(screen.getByTestId("upgrade-pinned-banner")).toBeInTheDocument();

    // 2. Success path: rollbackServerUpgrade resolves, cache clears & refetches, banner disappears
    mockApi.rollbackServerUpgrade.mockResolvedValueOnce({
      ...plannedUpgrade,
      status: "rolled_back",
      error_message: "operator discarded upgrade plan",
    });
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-p55",
      items: [
        {
          ...plannedUpgrade,
          status: "rolled_back",
          error_message: "operator discarded upgrade plan",
        },
      ],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });

    await user.click(await screen.findByTestId("banner-discard-upgrade-btn"));
    await user.click(await screen.findByTestId("confirm-discard-upgrade-btn"));

    await waitFor(() =>
      expect(mockApi.rollbackServerUpgrade).toHaveBeenLastCalledWith(
        "srv-p55",
        "upg-planned-discard-1",
        { reason: "operator discarded upgrade plan" },
      ),
    );
    await waitFor(() => {
      expect(
        screen.queryByTestId("upgrade-pinned-banner"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("upgrade-outcome-banner"),
      ).not.toBeInTheDocument();
    });
  });

  it("ignores modpack_install rows (planned or failed) in active and outcome banners", async () => {
    const stagedModpack = {
      id: "mp-staged-1",
      server_id: "srv-p55",
      kind: "modpack_install",
      mode: "advanced",
      status: "planned",
      source_mc: "1.21.1",
      target_mc: "1.21.1",
      source_loader_id: "fabric",
      source_loader_version: "0.16.10",
      target_loader_id: "fabric",
      target_loader_version: "0.16.14",
      target_lec_key: null,
      upgrade_branch: null,
      operation_id: null,
      journal_id: null,
      previous_main_sha: null,
      target_main_sha: null,
      pre_upgrade_backup_id: null,
      class_c_snapshot_id: null,
      data_template_id: null,
      plan: null,
      matrix: null,
      manual_blockers: null,
      pinned_until_confirm: false,
      health_gate_passed: false,
      reminder_72h_overdue: false,
      error_code: null,
      error_message: null,
      confirmed_at: null,
      rolled_back_at: null,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    };
    const failedModpack = {
      ...stagedModpack,
      id: "mp-failed-1",
      status: "failed",
      error_code: "CONFLICT",
      error_message: "Export path collides",
    };

    mockApi.listServerUpgrades.mockResolvedValueOnce({
      server_id: "srv-p55",
      items: [failedModpack, stagedModpack],
      active_upgrade: stagedModpack,
      banner_active: false,
      reminder_72h_overdue: false,
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    await waitFor(() => expect(mockApi.listServerUpgrades).toHaveBeenCalledWith("srv-p55"));
    expect(screen.queryByTestId("upgrade-pinned-banner")).not.toBeInTheDocument();
    expect(screen.queryByTestId("upgrade-outcome-banner")).not.toBeInTheDocument();
  });

  it("renders two-button Keep/Exclude defaulting to Exclude for incompatible rows, keeps 2-button mode after re-plan, and ignores phantom optional blockers", async () => {
    const user = userEvent.setup();
    const incompatibleOnlyMatrix: CompatibilityMatrixPayload = {
      ...CLEAN_MATRIX,
      entries: [
        WARNING_ENTRY,
        BROKEN_ENTRY,
        {
          ...BROKEN_ENTRY,
          path: "plugins/ViaVersion.jar#optional:NpvuJQoq",
          status: "blocker: no_target_build",
          is_blocker: true,
        },
      ],
      excluded_paths: [],
      kept_paths: [],
      has_blockers: true,
      blockers_count: 2,
    };
    const replannedExcludedMatrix: CompatibilityMatrixPayload = {
      ...CLEAN_MATRIX,
      entries: [
        WARNING_ENTRY,
        {
          ...BROKEN_ENTRY,
          status: "remove",
          excluded_by_operator: true,
          action_label: "excluded",
          has_compatible_build: false,
          is_blocker: false,
        },
      ],
      excluded_paths: ["mods/BrokenMod.jar"],
      kept_paths: [],
      has_blockers: false,
      blockers_count: 0,
    };
    const replannedKeptMatrix: CompatibilityMatrixPayload = {
      ...CLEAN_MATRIX,
      entries: [
        WARNING_ENTRY,
        {
          ...BROKEN_ENTRY,
          status: "carried",
          kept_by_operator: true,
          action_label: "kept_current",
          has_compatible_build: false,
          is_blocker: false,
        },
      ],
      excluded_paths: [],
      kept_paths: ["mods/BrokenMod.jar"],
      has_blockers: false,
      blockers_count: 0,
    };

    mockApi.planServerUpgrade
      .mockResolvedValueOnce({
        ...UPGRADE_BASE,
        mode: "advanced",
        matrix: incompatibleOnlyMatrix,
        status: "blocked",
      })
      .mockResolvedValueOnce({
        ...UPGRADE_BASE,
        mode: "advanced",
        matrix: replannedKeptMatrix,
        status: "planned",
      })
      .mockResolvedValueOnce({
        ...UPGRADE_BASE,
        mode: "advanced",
        matrix: replannedExcludedMatrix,
        status: "planned",
      });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));

    await screen.findByTestId("upgrade-compatibility-matrix");

    // Modal header uses the dedicated version-switch icon, not the retry/restart icon
    const dialog = screen.getByRole("dialog");
    expect(dialog.querySelector('path[d="m21 16-4 4-4-4"]')).toBeInTheDocument();

    // Incompatible row renders ONLY Keep and Exclude (no Auto), and defaults to Exclude
    expect(
      screen.queryByTestId("auto-entry-mods/BrokenMod.jar"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("keep-entry-mods/BrokenMod.jar"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("exclude-entry-mods/BrokenMod.jar"),
    ).toBeInTheDocument();
    // Compatible/custom row still renders Auto
    expect(
      screen.getByTestId("auto-entry-mods/UnresolvedLib.jar"),
    ).toBeInTheDocument();
    // Phantom #optional: row is hidden and does NOT disable Review changes
    expect(
      screen.queryByTestId("matrix-row-plugins/ViaVersion.jar#optional:NpvuJQoq"),
    ).not.toBeInTheDocument();

    const continueBtn = screen.getByTestId("continue-upgrade-btn");
    expect(continueBtn).toBeEnabled();

    // Toggle to Keep -> stays in 2-button mode (no Auto)
    await user.click(screen.getByTestId("keep-entry-mods/BrokenMod.jar"));
    expect(
      screen.queryByTestId("auto-entry-mods/BrokenMod.jar"),
    ).not.toBeInTheDocument();

    // Switch back to Exclude and click Review changes -> re-plans and advances straight to Step 3
    await user.click(screen.getByTestId("exclude-entry-mods/BrokenMod.jar"));
    await user.click(screen.getByTestId("continue-upgrade-btn"));
    expect(await screen.findByTestId("main-upgrade-apply-card")).toBeInTheDocument();
  });

  it("blocks both direct main update and sandbox test while a branch sandbox is running, without suggesting the sandbox as a workaround", async () => {
    const user = userEvent.setup();
    mockApi.getServerBranches.mockResolvedValue([
      { name: "main", runtime_status: "running", worktree_locked: false },
      { name: "test", runtime_status: "running", worktree_locked: true },
    ]);
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      mode: "advanced",
      source_mc: "1.20.4",
      target_mc: "1.21.4",
      matrix: CLEAN_MATRIX,
      status: "planned",
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(screen.getByTestId("continue-upgrade-btn"));

    // Unified single Apply card (no redundant summary strip)
    expect(screen.queryByTestId("step3-plan-summary-strip")).not.toBeInTheDocument();
    expect(await screen.findByTestId("main-upgrade-apply-card")).toBeInTheDocument();
    expect(screen.queryByTestId("force-upgrade-world-toggle")).not.toBeInTheDocument();

    // Direct mode: names the running sandbox, no misleading sandbox suggestion, CTA disabled
    const warning = await screen.findByTestId("main-sandbox-lock-warning");
    expect(warning).toHaveTextContent(/Stop running sandbox test before updating main\./i);
    expect(warning).not.toHaveTextContent(/Test in isolated sandbox first/i);
    expect(screen.getByTestId("apply-upgrade-live-btn")).toBeDisabled();

    // Sandbox mode: explains the one-active-test-branch limit and disables the CTA too
    await user.click(screen.getByTestId("apply-mode-sandbox"));
    expect(screen.getByTestId("force-upgrade-world-toggle")).toBeInTheDocument();
    expect(screen.getByTestId("main-sandbox-lock-warning")).toHaveTextContent(
      /Stop running sandbox test first.*only 1 active test branch can run per server/i,
    );
    expect(screen.getByTestId("prepare-upgrade-test-btn")).toBeDisabled();
  });

  it("blocks direct main update but keeps sandbox test enabled when a branch is stopped with a locked worktree", async () => {
    const user = userEvent.setup();
    mockApi.getServerBranches.mockResolvedValue([
      { name: "main", runtime_status: "running", worktree_locked: false },
      { name: "test", runtime_status: "stopped", worktree_locked: true },
    ]);
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      mode: "advanced",
      source_mc: "1.20.4",
      target_mc: "1.21.4",
      matrix: CLEAN_MATRIX,
      status: "planned",
    });

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(screen.getByTestId("continue-upgrade-btn"));

    const warning = await screen.findByTestId("main-sandbox-lock-warning");
    expect(warning).toHaveTextContent(/worktree of test is locked/i);
    expect(screen.getByTestId("apply-upgrade-live-btn")).toBeDisabled();

    await user.click(screen.getByTestId("apply-mode-sandbox"));
    expect(screen.queryByTestId("main-sandbox-lock-warning")).not.toBeInTheDocument();
    expect(screen.getByTestId("prepare-upgrade-test-btn")).toBeEnabled();
  });

  it("surfaces a 409 sandbox-limit conflict from prepare-test inline in Step 3 without opening an operation", async () => {
    const user = userEvent.setup();
    mockApi.planServerUpgrade.mockResolvedValue({
      ...UPGRADE_BASE,
      mode: "advanced",
      source_mc: "1.20.4",
      target_mc: "1.21.4",
      matrix: CLEAN_MATRIX,
      status: "planned",
    });
    mockApi.prepareServerUpgradeTest.mockRejectedValue(
      new ApiError(
        409,
        "BRANCH_CONCURRENCY_LIMIT",
        "Branch 'test' is already running (limit: 1 active test branch per server). Stop 'test' first, then start this branch.",
      ),
    );

    renderWithProviders(
      <SafeUpgradeWizardModal
        serverId="srv-p55"
        isOpen
        onClose={vi.fn()}
        serverMode="advanced"
        serverType="fabric"
        currentMc="1.20.4"
      />,
    );

    const targetMc = screen.getByLabelText("Target Minecraft");
    await user.clear(targetMc);
    await user.type(targetMc, "1.21.4");
    await user.click(screen.getByTestId("plan-upgrade-btn"));
    await screen.findByTestId("upgrade-compatibility-matrix");
    await user.click(screen.getByTestId("continue-upgrade-btn"));
    await user.click(await screen.findByTestId("apply-mode-sandbox"));
    await user.click(screen.getByTestId("prepare-upgrade-test-btn"));

    const banner = await screen.findByTestId("upgrade-error-banner");
    expect(banner).toHaveTextContent(/Branch 'test' is already running/);
    expect(screen.queryByTestId("upgrade-live-progress-card")).not.toBeInTheDocument();
    expect(screen.getByTestId("prepare-upgrade-test-btn")).toBeEnabled();
  });

  it("uses the version-switch icon on UpgradePinnedBanner in-progress banner and resume button", async () => {
    mockApi.listServerUpgrades.mockResolvedValueOnce({
      server_id: "srv-p55",
      items: [],
      active_upgrade: {
        ...UPGRADE_BASE,
        status: "planned",
        target_mc: "1.21.4",
      },
      banner_active: false,
      reminder_72h_overdue: false,
    });

    renderWithProviders(<UpgradePinnedBanner serverId="srv-p55" />);

    const banner = await screen.findByTestId("upgrade-pinned-banner");
    const resumeBtn = screen.getByTestId("banner-resume-upgrade-btn");
    expect(banner.querySelectorAll('path[d="m21 16-4 4-4-4"]').length).toBeGreaterThanOrEqual(2);
    expect(resumeBtn.querySelector('path[d="m21 16-4 4-4-4"]')).toBeInTheDocument();
  });
});
