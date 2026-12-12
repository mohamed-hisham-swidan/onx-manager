import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within, act, renderHook } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { DashboardPage } from "./DashboardPage";
import { useActivityStore } from "@/stores/activityStore";
import { useAttentionAckStore } from "@/stores/attentionAckStore";
import { useToastStore } from "@/stores/toastStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import type { ServerResponse } from "@/server_manager/types";
import type {
  BackupResponse,
  HealthDashboardResponse,
  HealthResponse,
  HostResourceBudget,
  ScheduleResponse,
} from "@/types";
import type { MetricsSnapshot } from "@/services/api";

const mockServers: ServerResponse[] = [
  {
    server_id: "srv-1",
    name: "Online Server",
    server_type: "vanilla",
    minecraft_version: "1.21.4",
    status: "running",
    group_id: "default",
    port: 25565,
    motd: "",
    max_players: 20,
    gamemode: "survival",
    difficulty: "easy",
    max_memory_mb: 4096,
    cpu_cores: 0,
    uptime_seconds: 3720,
    mode: "simple",
    active_branch: "main",
    created_at: "",
    updated_at: "",
  },
  {
    server_id: "srv-2",
    name: "Stopped Server",
    server_type: "paper",
    minecraft_version: "1.21",
    status: "stopped",
    group_id: "default",
    port: 25566,
    motd: "§aWelcome Home",
    max_players: 10,
    gamemode: "creative",
    difficulty: "peaceful",
    max_memory_mb: 4096,
    mode: "simple",
    created_at: "",
    updated_at: "",
  },
  {
    server_id: "srv-3",
    name: "Crashed Server",
    server_type: "fabric",
    minecraft_version: "1.20.4",
    status: "crashed",
    group_id: "default",
    port: 25567,
    motd: "",
    max_players: 20,
    gamemode: "survival",
    difficulty: "normal",
    max_memory_mb: 4096,
    mode: "advanced",
    active_branch: "staging",
    created_at: "",
    updated_at: "",
  },
];

const mockBudget: HostResourceBudget = {
  total_ram_mb: 16384,
  os_reserve_ram_mb: 4096,
  allocatable_ram_mb: 12288,
  allocated_ram_mb: 4096,
  available_ram_mb: 8192,
  total_cpus: 8,
  reserved_cpus: 2,
  allocatable_cpus: 6,
  allocated_cpus: 0,
  available_cpus: 6,
  profile: "local",
  ram_reserve_override_mb: 0,
  cpu_reserve_override: 0,
  disk_path: "/var/lib/onx",
  disk_total_bytes: 100 * 1024 * 1024 * 1024,
  disk_used_bytes: 80 * 1024 * 1024 * 1024,
  disk_free_bytes: 20 * 1024 * 1024 * 1024,
  host_cpu_percent: 12.5,
  host_ram_used_mb: 6144,
  allocations: [
    {
      id: "srv-1",
      name: "Online Server",
      kind: "server",
      status: "running",
      ram_mb: 4096,
      cpu_cores: 0,
    },
  ],
};

const mockHealth: HealthResponse = {
  status: "ok",
  version: "1.4.2",
  database: "connected",
  uptime_seconds: 3900,
  docker: true,
};

const mockHealthDashboard: HealthDashboardResponse = {
  total_servers: 3,
  healthy: 2,
  warning: 1,
  critical: 0,
  broken: 0,
  unknown: 0,
  pending: 0,
  servers: [],
};

const mockBackups: BackupResponse[] = [
  {
    backup_id: "bk-1",
    server_id: "srv-1",
    backup_type: "full",
    status: "completed",
    size_bytes: Math.round(1.5 * 1024 * 1024 * 1024),
    checksum: "abc",
    error_message: "",
    created_at: new Date(Date.now() - 120_000).toISOString(),
    completed_at: new Date(Date.now() - 60_000).toISOString(),
    tier: "tier_1",
    pinned: false,
  },
];

const mockSchedules: ScheduleResponse[] = [
  {
    id: "sch-1",
    name: "Nightly",
    cron_expression: "0 3 * * *",
    task_name: "backup",
    params: { server_id: "srv-1" },
    enabled: true,
    last_run_at: null,
    created_at: null,
  },
  {
    id: "sch-2",
    name: "Evening",
    cron_expression: "0 18 * * *",
    task_name: "backup",
    params: { server_id: "srv-1" },
    enabled: true,
    last_run_at: null,
    created_at: null,
  },
];

const mockMetrics: MetricsSnapshot[] = [
  {
    timestamp: "2026-11-23T11:59:50Z",
    tps: 19.8,
    players: 3,
    ram_used_mb: 2457.6,
    cpu_percent: 28.0,
  },
  {
    timestamp: "2026-11-23T12:00:00Z",
    tps: 19.8,
    players: 3,
    ram_used_mb: 2457.6,
    cpu_percent: 34.5,
  },
];

const startMutateMock = vi.fn();
const stopMutateMock = vi.fn();
const restartMutateMock = vi.fn();
const retryMutateMock = vi.fn();
const refetchServersMock = vi.fn();
const refetchBudgetMock = vi.fn();

const mockApi = {
  health: vi.fn(),
  getSetupStatus: vi.fn(),
  getHealthDashboard: vi.fn(),
  getHostResources: vi.fn(),
  getMetrics: vi.fn(),
  listBackups: vi.fn(),
  listSchedules: vi.fn(),
  listOperations: vi.fn(),
  getOperation: vi.fn(),
  getServerActivity: vi.fn(),
  getMe: vi.fn(),
  getServer: vi.fn(),
};

vi.mock("@/server_manager/hooks/useServers", () => ({
  useServersList: vi.fn(),
  useStartServer: vi.fn(),
  useStopServer: vi.fn(),
  useRestartServer: vi.fn(),
  useRetryProvisioningServer: vi.fn(),
}));

vi.mock("@/server_manager/hooks/useHostResources", () => ({
  useHostResources: vi.fn(),
}));

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api");
  return {
    ...actual,
    createAuthenticatedApi: vi.fn(() => mockApi),
  };
});

import {
  useRestartServer,
  useRetryProvisioningServer,
  useServersList,
  useStartServer,
  useStopServer,
} from "@/server_manager/hooks/useServers";
import { useHostResources } from "@/server_manager/hooks/useHostResources";
import { useSchedulesList } from "@/server_manager/hooks/useBackups";
import { queryKeys } from "@/services/queryClient";

function makeQueryClient(seedAdmin = true) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (seedAdmin) {
    qc.setQueryData(["auth", "me"], {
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
  }
  return qc;
}

function renderPage(customQc?: QueryClient) {
  const client = customQc ?? makeQueryClient();
  return {
    qc: client,
    ...render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route path="/" element={<DashboardPage />} />
            <Route
              path="/servers/:serverId/console"
              element={<div data-testid="attached-console-route">Attached Console</div>}
            />
            <Route
              path="/servers/:serverId/settings"
              element={<div data-testid="server-settings-route">Server Settings</div>}
            />
            <Route
              path="/servers/:serverId"
              element={<div data-testid="server-detail-route">Server Detail</div>}
            />
            <Route
              path="/servers"
              element={<div data-testid="servers-page-route">Servers Page</div>}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

describe("DashboardPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useActivityStore.getState().clear();
    useAttentionAckStore.getState().clear();
    useToastStore.getState().clear();
    useOperationStore.setState({ operations: {}, activeDetailsId: null });

    vi.mocked(useServersList).mockReturnValue({
      data: mockServers,
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    vi.mocked(useHostResources).mockReturnValue({
      data: mockBudget,
      isLoading: false,
      refetch: refetchBudgetMock,
    } as unknown as ReturnType<typeof useHostResources>);

    vi.mocked(useStartServer).mockReturnValue({
      mutate: startMutateMock,
      isPending: false,
    } as unknown as ReturnType<typeof useStartServer>);

    vi.mocked(useStopServer).mockReturnValue({
      mutate: stopMutateMock,
      isPending: false,
    } as unknown as ReturnType<typeof useStopServer>);

    vi.mocked(useRestartServer).mockReturnValue({
      mutate: restartMutateMock,
      isPending: false,
    } as unknown as ReturnType<typeof useRestartServer>);

    vi.mocked(useRetryProvisioningServer).mockReturnValue({
      mutate: retryMutateMock,
      isPending: false,
    } as unknown as ReturnType<typeof useRetryProvisioningServer>);

    mockApi.health.mockResolvedValue(mockHealth);
    mockApi.getSetupStatus.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "1.4.2",
      deployment_profile: "vps",
    });
    mockApi.getHealthDashboard.mockResolvedValue(mockHealthDashboard);
    mockApi.getMetrics.mockResolvedValue(mockMetrics);
    mockApi.listBackups.mockResolvedValue(mockBackups);
    mockApi.listSchedules.mockResolvedValue(mockSchedules);
    mockApi.listOperations.mockResolvedValue([]);
    mockApi.getServerActivity.mockResolvedValue({ items: [], total: 0, limit: 5, offset: 0 });
    mockApi.getMe.mockResolvedValue({
      user_id: "u1",
      username: "admin",
      roles: ["admin"],
    });
  });

  it("renders real /health daemon status strip, heading, and zero N+1 getServer calls", async () => {
    renderPage();

    expect(screen.getByRole("heading", { name: "Dashboard" })).toBeInTheDocument();
    expect(await screen.findByText("Docker Connected")).toBeInTheDocument();
    expect(screen.getByText("Database Ready")).toBeInTheDocument();
    expect(screen.getByText("v1.4.2")).toBeInTheDocument();
    expect(await screen.findByText(/Panel Up 1h 5m/i)).toBeInTheDocument();

    expect(mockApi.getServer).not.toHaveBeenCalled();
  });

  it("renders Docker Offline critical banner when /health reports docker: false", async () => {
    mockApi.health.mockResolvedValue({ ...mockHealth, docker: false });
    renderPage();

    expect(await screen.findByText("Docker Offline")).toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/Docker engine is offline/i);
  });

  it("shows host usage alongside ONX server usage and allocation, with backup and fleet totals", async () => {
    renderPage();

    const fleetRegion = screen.getByRole("region", { name: "Fleet and Players" });
    expect(within(fleetRegion).getByText("1 / 3")).toBeInTheDocument();
    expect(await within(fleetRegion).findByText("1 health warn")).toBeInTheDocument();
    expect(within(fleetRegion).getByRole("link", { name: "1 Online" })).toHaveAttribute(
      "href",
      "/servers?status=running",
    );
    expect(within(fleetRegion).getByRole("link", { name: "1 Offline" })).toHaveAttribute(
      "href",
      "/servers?status=stopped",
    );
    expect(within(fleetRegion).getByRole("link", { name: "1 Attention" })).toHaveAttribute(
      "href",
      "/servers?status=attention",
    );

    const computeRegion = screen.getByRole("region", { name: "CPU & TPS" });
    expect(await within(computeRegion).findByText("34.5%")).toBeInTheDocument();
    expect(within(computeRegion).getByText("19.8 TPS")).toBeInTheDocument();
    expect(within(computeRegion).getByText("Server CPU")).toBeInTheDocument();
    expect(within(computeRegion).getByText(/Host 12\.5%/)).toBeInTheDocument();

    const memRegion = screen.getByRole("region", { name: "Memory and Capacity" });
    expect(within(memRegion).getByText("Host Memory")).toBeInTheDocument();
    expect(within(memRegion).getByText("6.0 GB")).toBeInTheDocument();
    expect(within(memRegion).getByText(/16\.0 GB/)).toBeInTheDocument();
    expect(within(memRegion).getByText("Servers use 2.4 GB")).toBeInTheDocument();
    expect(within(memRegion).getByTitle("4.0 GB allocated / 12.0 GB budget")).toBeInTheDocument();

    const storageRegion = screen.getByRole("region", { name: "Host Storage" });
    expect(within(storageRegion).getByText("20.0 GB")).toBeInTheDocument();
    expect(within(storageRegion).getByText(/100\.0 GB total/)).toBeInTheDocument();

    expect(screen.queryByRole("region", { name: "Host Resource Budget" })).not.toBeInTheDocument();

    const backupRegion = screen.getByRole("region", { name: "Backups and Schedules" });
    expect(await within(backupRegion).findByText("1.5 GB")).toBeInTheDocument();
    expect(within(backupRegion).getByText("1 saved")).toBeInTheDocument();
    expect(within(backupRegion).getByRole("link", { name: "Backups" })).toHaveAttribute(
      "href",
      "/backups",
    );
    expect(within(backupRegion).getByRole("link", { name: "2 scheduled" })).toHaveAttribute(
      "href",
      "/backups?tab=schedules",
    );
    expect(screen.queryByText("0.5 GB")).not.toBeInTheDocument();
  });

  it("navigates attention banner to single crashed server console or filtered servers page for multiple", () => {
    renderPage();
    const consoleLink = screen.getByRole("link", { name: "Open Console" });
    expect(consoleLink).toHaveAttribute("href", "/servers/srv-3/console");

    vi.mocked(useServersList).mockReturnValue({
      data: [
        mockServers[0],
        mockServers[2],
        { ...mockServers[1], server_id: "srv-4", name: "Broken Four", status: "broken" },
      ],
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    renderPage();
    const inspectLink = screen.getByRole("link", { name: "Inspect Servers" });
    expect(inspectLink).toHaveAttribute("href", "/servers?status=attention");
  });

  it("hides Create, Import, Start All, and per-server power buttons for viewer role", async () => {
    mockApi.getMe.mockResolvedValue({
      user_id: "viewer-1",
      username: "viewer",
      roles: ["viewer"],
      permissions: ["server:read"],
    });

    renderPage(makeQueryClient(false));
    await waitFor(() => {
      expect(screen.queryByRole("link", { name: "New Server" })).not.toBeInTheDocument();
    });
    expect(screen.queryByRole("link", { name: "Import" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start All" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restart" })).not.toBeInTheDocument();
  });

  it("shows Check now on the starting server row instead of a StartingMonitorBanner", () => {
    vi.mocked(useServersList).mockReturnValue({
      data: [{ ...mockServers[1], status: "starting" }],
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    renderPage();
    expect(screen.queryByLabelText("Starting monitor")).not.toBeInTheDocument();
    expect(screen.getByText("Stopped Server")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Check now/i }));
    expect(refetchServersMock).toHaveBeenCalledTimes(1);
  });

  it("supports ErrorState with Retry and 0-server EmptyState with both Create and Import CTAs", () => {
    vi.mocked(useServersList).mockReturnValue({
      data: undefined,
      isLoading: false,
      error: new Error("Backend unreachable"),
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    renderPage();
    expect(screen.getByText("Backend unreachable")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Try Again/i }));
    expect(refetchServersMock).toHaveBeenCalledTimes(1);
    expect(refetchBudgetMock).toHaveBeenCalledTimes(1);

    vi.mocked(useServersList).mockReturnValue({
      data: [],
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    renderPage();
    expect(screen.getByText("Launch your first Minecraft server")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Create Server" })).toHaveAttribute(
      "href",
      "/servers/create",
    );
    expect(screen.getByRole("link", { name: "Import Existing Server" })).toHaveAttribute(
      "href",
      "/servers/import",
    );
  });

  it("preserves stretched links, copies full join address with toast, locks only clicked server on busy, supports Restart/Retry, and Start All confirmation", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });

    const serversWithFailedProv: ServerResponse[] = [
      ...mockServers,
      {
        ...mockServers[1],
        server_id: "srv-4",
        name: "Failed Provision",
        status: "provisioning_failed",
        provisioning_retryable: true,
        provisioning_error: "Container pull failed",
        port: 25568,
      },
    ];

    vi.mocked(useServersList).mockReturnValue({
      data: serversWithFailedProv,
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    // Keep start pending (never calls onSettled) so we verify per-server busyServerIds lock!
    startMutateMock.mockImplementation(() => undefined);

    renderPage();

    // Stretched link & ServerIcon render
    const onlineLink = screen.getByRole("link", { name: "Online Server" });
    expect(onlineLink).toHaveAttribute("href", "/servers/srv-1/console");
    expect(onlineLink.className).toContain("after:absolute");
    expect(onlineLink.className).toContain("after:inset-0");

    // Full join address copy + toast
    const copyBtn = screen.getByRole("button", { name: "Copy join address localhost:25565" });
    fireEvent.click(copyBtn);
    expect(writeText).toHaveBeenCalledWith("localhost:25565");
    expect(useToastStore.getState().toasts.some((t) => t.title === "Address copied")).toBe(true);

    // Restart click
    fireEvent.click(screen.getByRole("button", { name: "Restart" }));
    expect(restartMutateMock).toHaveBeenCalledWith("srv-1", expect.any(Object));

    // Retry provisioning click
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retryMutateMock).toHaveBeenCalledWith("srv-4", expect.any(Object));
    expect(screen.getByText("Container pull failed")).toBeInTheDocument();

    // Per-server busy lock: click Start on srv-2 -> srv-3's Start stays enabled!
    const stoppedCard = screen.getByRole("link", { name: "Stopped Server" }).closest(".group") as HTMLElement;
    const crashedCard = screen.getByRole("link", { name: "Crashed Server" }).closest(".group") as HTMLElement;
    fireEvent.click(within(stoppedCard).getByRole("button", { name: "Start" }));
    expect(within(stoppedCard).getByRole("button", { name: "Starting..." })).toBeDisabled();
    expect(within(crashedCard).getByRole("button", { name: "Start" })).not.toBeDisabled();

    // Safe Start All confirmation dialog
    fireEvent.click(screen.getByRole("button", { name: "Start All" }));
    expect(screen.getByText(/Start 2 servers\?/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Start All Servers" }));
    expect(startMutateMock).toHaveBeenCalledTimes(3);
  });

  it("stops a running server with one click on the dashboard without a blocking modal", () => {
    renderPage();
    const stopBtn = screen.getByRole("button", { name: "Stop" });
    expect(stopBtn).toHaveTextContent("Stop");

    fireEvent.click(stopBtn);

    expect(stopMutateMock).toHaveBeenCalledTimes(1);
    expect(stopMutateMock).toHaveBeenCalledWith("srv-1", expect.any(Object));
    expect(screen.queryByText("Sure?")).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows every server on the dashboard with no search or status filters (filtering lives on Servers)", () => {
    renderPage();

    expect(screen.getByText("Online Server")).toBeInTheDocument();
    expect(screen.getByText("Stopped Server")).toBeInTheDocument();
    expect(screen.getByText("Crashed Server")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search name, port, loader...")).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search servers, branches or addresses")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Search servers")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Offline \(\d+\)/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();

    // Dedicated Servers page is one click away, and KPI links deep-link its filters.
    expect(screen.getByRole("link", { name: /All Servers/i })).toHaveAttribute("href", "/servers");
    expect(screen.getByRole("link", { name: "1 Offline" })).toHaveAttribute(
      "href",
      "/servers?status=stopped",
    );
  });

  it("renders no fake daemon logs, puts Host Storage on the KPI strip, and has no endpoint footer", () => {
    renderPage();

    expect(screen.getByRole("heading", { name: "Activity & Tasks" })).toBeInTheDocument();
    expect(screen.queryByText(/ONX Manager v0\.1\.0/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\/var\/run\/docker\.sock/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\[SYS\]/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\[DOCKER\]/i)).not.toBeInTheDocument();

    expect(screen.queryByText("Quick Console")).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Select server console" })).not.toBeInTheDocument();
    const storageRegion = screen.getByRole("region", { name: "Host Storage" });
    expect(within(storageRegion).getByText("20.0 GB")).toBeInTheDocument();
    expect(within(storageRegion).getByText(/100\.0 GB total/)).toBeInTheDocument();
    expect(screen.queryByText("Active Endpoints")).not.toBeInTheDocument();
    expect(screen.queryByText("No public tunnels active")).not.toBeInTheDocument();
    expect(screen.queryByText(/Disk Free:/i)).not.toBeInTheDocument();
  });

  it("degrades cleanly for viewer roles when host resources are unavailable", () => {
    vi.mocked(useHostResources).mockReturnValue({
      data: undefined,
      isLoading: false,
      refetch: refetchBudgetMock,
    } as unknown as ReturnType<typeof useHostResources>);

    renderPage();

    expect(screen.queryByRole("region", { name: "Host Storage" })).not.toBeInTheDocument();
    expect(screen.queryByText("No public tunnels active")).not.toBeInTheDocument();
    expect(screen.queryByText(/NaN/i)).not.toBeInTheDocument();
    const memoryRegion = screen.getByRole("region", { name: "Memory and Capacity" });
    const memory = within(memoryRegion);
    expect(memory.getByText("Host Memory")).toBeInTheDocument();
    expect(memory.getByText("Unavailable")).toBeInTheDocument();
    expect(memory.getByTitle(/4\.0 GB allocated/)).toBeInTheDocument();
    expect(memory.queryByTitle(/budget/)).not.toBeInTheDocument();
    expect(memory.queryByText(/budget/)).not.toBeInTheDocument();
  });

  it("ignores orphaned critical health entries for deleted servers and keeps left fleet panel unstretched", async () => {
    vi.mocked(useServersList).mockReturnValue({
      data: [mockServers[0]], // only srv-1 exists and is healthy/running
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    mockApi.getHealthDashboard.mockResolvedValue({
      total_servers: 8,
      healthy: 1,
      warning: 0,
      critical: 7,
      broken: 0,
      unknown: 0,
      pending: 0,
      servers: [
        {
          server_id: "srv-1",
          status: "healthy",
          trend: "stable",
          contributing_factors: [],
          last_updated: "2026-11-24T00:00:00Z",
        },
        {
          server_id: "ghost-srv-1",
          status: "critical",
          trend: "declining",
          contributing_factors: ["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
          last_updated: "2026-09-15T00:00:00Z",
        },
      ],
    });

    renderPage();

    const fleetRegion = await screen.findByRole("region", { name: "Fleet and Players" });
    expect(within(fleetRegion).queryByText(/health warn/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    // Fleet panel fills the measured slot with min-h-0 instead of forcing h-full.
    const fleetHeading = screen.getByRole("heading", { name: "Fleet Overview" });
    const fleetHeader = fleetHeading.closest(".rounded-t-xl");
    expect(fleetHeader).not.toBeNull();
    const fleetPanel = fleetHeader?.parentElement;
    expect(fleetPanel?.className).toContain("min-h-0");
    expect(fleetPanel?.className).toContain("flex-1");
    expect(fleetPanel?.className).not.toContain("h-full");
  });

  it("hides attention banner once the crashed server console has been opened and re-shows on a new crash", async () => {
    const crashedWithTime: ServerResponse = {
      ...mockServers[2],
      updated_at: "2026-11-28T08:00:00Z",
    };

    vi.mocked(useServersList).mockReturnValue({
      data: [mockServers[0], crashedWithTime],
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    mockApi.getHealthDashboard.mockResolvedValue({
      ...mockHealthDashboard,
      critical: 1,
      servers: [
        {
          server_id: "srv-3",
          status: "critical",
          trend: "declining",
          contributing_factors: ["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
          last_updated: "2026-11-28T08:00:01Z",
        },
      ],
    });

    const { rerender, qc } = renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Crashed Server needs attention (crashed).");

    act(() => {
      useAttentionAckStore.getState().acknowledge("srv-3", "crashed", "2026-11-28T08:00:00Z");
    });

    await waitFor(() => {
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    // A subsequent newer crash re-displays the attention notification
    vi.mocked(useServersList).mockReturnValue({
      data: [
        mockServers[0],
        { ...crashedWithTime, updated_at: "2026-11-28T09:00:00Z" },
      ],
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    rerender(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route path="/" element={<DashboardPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("Crashed Server needs attention (crashed).");
  });

  it("ignores stale critical health entries for cleanly stopped servers in banner and KPI strip", async () => {
    vi.mocked(useServersList).mockReturnValue({
      data: [mockServers[0], mockServers[1]], // srv-1 running, srv-2 stopped
      isLoading: false,
      error: null,
      refetch: refetchServersMock,
    } as unknown as ReturnType<typeof useServersList>);

    mockApi.getHealthDashboard.mockResolvedValue({
      ...mockHealthDashboard,
      total_servers: 2,
      healthy: 1,
      critical: 1,
      servers: [
        {
          server_id: "srv-1",
          status: "healthy",
          trend: "stable",
          contributing_factors: [],
          last_updated: "2026-11-28T09:00:00Z",
        },
        {
          server_id: "srv-2",
          status: "critical",
          trend: "declining",
          contributing_factors: ["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
          last_updated: "2026-11-28T07:55:40Z",
        },
      ],
    });

    renderPage();

    const fleetRegion = await screen.findByRole("region", { name: "Fleet and Players" });
    expect(within(fleetRegion).queryByText(/health warn/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("refreshes a previously cached empty schedule list to one active backup schedule", async () => {
    const qc = makeQueryClient();
    qc.setQueryData(queryKeys.schedules.list(), []);
    mockApi.listSchedules.mockResolvedValue([
      {
        id: "sch-run",
        name: "Nightly",
        cron_expression: "0 3 * * *",
        task_name: "run_backup_task",
        params: { server_id: "srv-1" },
        enabled: true,
        last_run_at: null,
        created_at: null,
      },
      {
        id: "sch-paused",
        name: "Paused",
        cron_expression: "0 6 * * *",
        task_name: "run_backup_task",
        params: { server_id: "srv-1" },
        enabled: false,
        last_run_at: null,
        created_at: null,
      },
      {
        id: "sch-metrics",
        name: "Metrics",
        cron_expression: "*/5 * * * *",
        task_name: "metrics_collect",
        params: {},
        enabled: true,
        last_run_at: null,
        created_at: null,
      },
    ] as ScheduleResponse[]);

    renderPage(qc);

    const backupRegion = screen.getByRole("region", { name: "Backups and Schedules" });
    expect(
      await within(backupRegion).findByRole("link", { name: "1 scheduled" }),
    ).toHaveAttribute("href", "/backups?tab=schedules");
    expect(within(backupRegion).queryByText("0 scheduled")).not.toBeInTheDocument();
    expect(within(backupRegion).queryByText("3 scheduled")).not.toBeInTheDocument();
  });

  it("shows the next enabled backup run as a shortcut to schedules", async () => {
    const nextRun = new Date(Date.now() + 35 * 60_000).toISOString();
    mockApi.listSchedules.mockResolvedValue([
      {
        id: "sch-next",
        name: "Tomorrow Nightly",
        cron_expression: "0 3 * * *",
        task_name: "run_backup_task",
        params: { server_id: "srv-1" },
        enabled: true,
        last_run_at: null,
        next_run_at: nextRun,
        created_at: null,
      },
    ] as ScheduleResponse[]);

    renderPage();

    expect(await screen.findByText("Next backup")).toBeInTheDocument();
    const card = screen.getByText("Next backup").closest("a");
    expect(card).not.toBeNull();
    expect(card).toHaveAttribute("href", "/backups?tab=schedules");
    expect(screen.getByText("Tomorrow Nightly")).toBeInTheDocument();
    expect(card?.textContent ?? "").toMatch(/in \d+m/);
    expect(card?.textContent ?? "").not.toContain("just now");
  });

  it("shares a fresh schedules query on mount, focus, and a minute interval", async () => {
    const qc = makeQueryClient();
    renderHook(() => useSchedulesList(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={qc}>{children}</QueryClientProvider>
      ),
    });

    await waitFor(() => {
      expect(mockApi.listSchedules).toHaveBeenCalled();
    });
    const query = qc.getQueryCache().find({ queryKey: queryKeys.schedules.list() });
    const options = query?.options as
      | { staleTime?: unknown; refetchOnWindowFocus?: unknown; refetchInterval?: unknown }
      | undefined;
    expect(options?.staleTime).toBe(0);
    expect(options?.refetchOnWindowFocus).toBe(true);
    expect(options?.refetchInterval).toBe(60_000);
  });
});
