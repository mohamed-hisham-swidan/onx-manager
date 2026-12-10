import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Routes, Route, useLocation, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, type MetricsSnapshot } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useAttentionAckStore } from "@/stores/attentionAckStore";
import type { RuntimeDiagnosticsResponse, ServerDetailResponse } from "@/server_manager/types";
import { ServerDetailPage } from "./ServerDetailPage";

function NavigateButton({ to, label }: { to: string; label: string }) {
  const navigate = useNavigate();
  return <button onClick={() => navigate(to)}>{label}</button>;
}

const { subscribeChannelsMock, unsubscribeChannelsMock, copyMock } = vi.hoisted(() => ({
  subscribeChannelsMock: vi.fn(),
  unsubscribeChannelsMock: vi.fn(),
  copyMock: vi.fn(),
}));

vi.mock("@/hooks/useWebSocket", () => ({
  subscribeChannels: subscribeChannelsMock,
  unsubscribeChannels: unsubscribeChannelsMock,
}));

const mockServer: ServerDetailResponse = {
  server_id: "srv-1",
  name: "Test Server",
  server_type: "vanilla",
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
  location_type: null,
  location_uri: null,
  root_path: null,
  working_directory: null,
  startup_jar: null,
  startup_command: null,
  primary_world: null,
  created_at: "2024-01-01T00:00:00Z",
  updated_at: "2024-01-01T00:00:00Z",
};

let mockData: ServerDetailResponse | null = mockServer;
let mockIsLoading = false;
let mockError: Error | null = null;

let mockRuntimeData: RuntimeDiagnosticsResponse | null = null;
let mockMetricsData: MetricsSnapshot[] | null = null;
let mockExposureData: { desired_state: string; aggregate_status: string; method?: string; targets?: Array<{ public_address: string | null }> } | null = null;

vi.mock("@/server_manager/hooks/useServerExposure", () => ({
  useServerExposure: vi.fn(() => ({
    exposure: mockExposureData,
    serverExposureQuery: { data: mockExposureData },
    agentStatusQuery: { data: null },
    portsQuery: { data: [] },
  })),
}));

vi.mock("@/server_manager/hooks/useServers", () => ({
  useServerDetail: vi.fn(() => ({
    data: mockData,
    isLoading: mockIsLoading,
    error: mockError,
  })),
  useServerRuntime: vi.fn(() => ({
    data: mockRuntimeData,
  })),
  useStartServer: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useStopServer: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useRestartServer: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useDeleteServer: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useRetryProvisioningServer: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));

vi.mock("@/server_manager/hooks/useServerMetrics", () => ({
  useServerMetrics: vi.fn(() => ({
    data: mockMetricsData,
  })),
}));

let mockBranchContext: {
  branch: string;
  gitBacked: boolean;
  isMainBranch: boolean;
  isReadOnly: boolean;
  setBranch: ReturnType<typeof vi.fn>;
} | null = null;

vi.mock("@/server_manager/context/ServerBranchContext", () => ({
  useServerBranchContext: vi.fn(() => mockBranchContext),
}));

vi.mock("@/server_manager/components/ServerConsole", () => ({
  ServerConsole: (props: { readOnly?: boolean; readOnlyBadge?: string; branch?: string }) => (
    <div
      data-testid="server-console"
      data-readonly={props.readOnly ? "true" : "false"}
      data-readonly-badge={props.readOnlyBadge ?? ""}
      data-branch={props.branch ?? ""}
    >
      Console
    </div>
  ),
}));

vi.mock("@/server_manager/components/Sparkline", () => ({
  Sparkline: () => <div data-testid="sparkline">Sparkline</div>,
}));

vi.mock("@/hooks/useClipboard", () => ({
  useClipboard: () => ({ copy: copyMock }),
}));

function SettingsRouteProbe() {
  const loc = useLocation();
  return <div data-testid="settings-route-target">{`${loc.pathname}${loc.search}`}</div>;
}

function renderPage(serverId = "srv-1") {
  const qc = new QueryClient();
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
  return {
    qc,
    ...render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[`/servers/${serverId}`]}>
          <Routes>
            <Route path="/servers/:serverId" element={<ServerDetailPage />} />
            <Route path="/servers/:serverId/settings" element={<SettingsRouteProbe />} />
            <Route path="/servers" element={<div data-testid="servers-list">Servers</div>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

describe("ServerDetailPage", () => {
  beforeEach(() => {
    useAttentionAckStore.getState().clear();
    mockData = mockServer;
    mockIsLoading = false;
    mockError = null;
    mockRuntimeData = null;
    mockMetricsData = null;
    mockExposureData = null;
    mockBranchContext = null;
    subscribeChannelsMock.mockClear();
    unsubscribeChannelsMock.mockClear();
  });

  afterEach(() => {
    window.localStorage.removeItem("onx_console_vitals_open_v1");
  });

  it("shows loading skeletons", () => {
    mockIsLoading = true;
    const { container } = renderPage();
    expect(container.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("shows error message on transient error", () => {
    mockError = new Error("Failed to load");
    renderPage();
    expect(screen.getByText("Failed to load")).toBeInTheDocument();
  });

  it("shows not-found state when data is empty", () => {
    mockData = null;
    renderPage();
    expect(screen.getByText("Server not found")).toBeInTheDocument();
  });

  it("shows not-found state (not a generic error) on a 404 response", () => {
    mockError = new ApiError(404, "NOT_FOUND", "Request failed with status 404");
    renderPage();
    expect(screen.getByText("Server not found")).toBeInTheDocument();
    expect(screen.queryByText("Request failed with status 404")).not.toBeInTheDocument();
  });

  it("toggles Runtime Info as a compact inline panel above the console with technical fields only", async () => {
    const user = userEvent.setup();
    mockData = { ...mockServer, root_path: "/data/servers/srv-1" };
    mockRuntimeData = {
      server_id: "srv-1",
      server_name: "Test Server",
      status: "running",
      alive: true,
      pid: 4242,
      provider: "docker",
      uptime_seconds: 3661,
      heartbeat_age_seconds: null,
      startup_duration_seconds: null,
      restart_count: 2,
      failure_code: null,
      failure_reason: null,
      last_logs: null,
      last_exception: null,
      last_verification_timestamp: null,
      supervised: false,
      runtime_handle: "onx-srv-1",
      provider_status: "running",
      last_crash_time: null,
      port: 25565,
      port_owner: null,
      tmux_session: null,
      jvm_command: null,
      internal_ip: "172.20.0.5",
      container_id: "abcdef0123456789" + "0".repeat(48),
      container_name: "onx-srv-1",
      java_version: "21",
      rcon_port: 25575,
      started_at: null,
      image: "eclipse-temurin:21-jre-jammy",
      owner_conflicts: [],
      validation_chain: [],
    };
    renderPage();
    const toggle = screen.getByTestId("open-runtime-info-btn");
    expect(screen.queryByTestId("server-runtime-info-panel")).not.toBeInTheDocument();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.queryByRole("dialog", { name: "Runtime Info" })).not.toBeInTheDocument();
    const panel = screen.getByTestId("server-runtime-info-panel");
    expect(panel).toBeInTheDocument();
    expect(panel).toHaveTextContent("PID");
    expect(panel).toHaveTextContent("4242");
    expect(panel).toHaveTextContent("Internal IP");
    expect(panel).toHaveTextContent("172.20.0.5");
    expect(panel).toHaveTextContent("Java 21 (OpenJDK)");
    expect(panel).toHaveTextContent("Game 25565");
    expect(panel).toHaveTextContent("RCON 25575");
    expect(panel).toHaveTextContent("1024 MB – 2048 MB");
    expect(panel).toHaveTextContent("/data/servers/srv-1");
    expect(panel).not.toHaveTextContent("MOTD");
    expect(panel).not.toHaveTextContent("Gamemode");
    expect(panel).not.toHaveTextContent("Difficulty");
    expect(panel).not.toHaveTextContent("Max Players");
    expect(panel).not.toHaveTextContent("View / Sim Distance");
    await user.click(toggle);
    expect(screen.queryByTestId("server-runtime-info-panel")).not.toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-expanded", "false");
  });

  it("opens Install Modpack modal and switches cleanly with Runtime Info panel", async () => {
    const user = userEvent.setup();
    mockData = { ...mockServer, server_type: "fabric" };
    renderPage();

    await user.click(screen.getByTestId("open-runtime-info-btn"));
    expect(screen.getByTestId("server-runtime-info-panel")).toBeInTheDocument();

    await user.click(screen.getByTestId("detail-open-modpack-wizard-btn"));
    expect(
      screen.queryByTestId("server-runtime-info-panel"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("dialog", { name: "Install Modpack" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Close Install Modpack" }));
    expect(
      screen.queryByRole("dialog", { name: "Install Modpack" }),
    ).not.toBeInTheDocument();
  });

  it("does not render MOTD or gameplay settings inside the Runtime Info panel", async () => {
    const user = userEvent.setup();
    mockData = { ...mockServer, motd: "\u00a7bWelcome\u00a7r &6to &ethe server" };
    renderPage();
    await user.click(screen.getByTestId("open-runtime-info-btn"));
    const panel = screen.getByTestId("server-runtime-info-panel");
    expect(panel).not.toHaveTextContent("Welcome to the server");
    expect(panel).not.toHaveTextContent("MOTD");
    expect(panel).not.toHaveTextContent("survival");
    expect(panel).not.toHaveTextContent("normal");
  });

  it("renders TPS Usage card with live metric value when running", () => {
    mockData = { ...mockServer, status: "running" };
    mockMetricsData = [
      {
        tps: 20.0,
        players: 3,
        ram_used_mb: 1024,
        cpu_percent: 10.0,
        timestamp: "2026-08-18T19:00:00Z",
      },
    ];
    renderPage();
    expect(screen.getByText("TPS & Tick Rate")).toBeInTheDocument();
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("20.0 (100%)");
  });

  it("moves the live summary out of the facts strip when Vitals is shown without remounting the console", async () => {
    const user = userEvent.setup();
    mockMetricsData = [
      {
        tps: 19.8,
        players: 3,
        ram_used_mb: 1024,
        cpu_percent: 10.0,
        timestamp: "2026-08-18T19:00:00Z",
      },
    ];
    renderPage();
    const strip = screen.getByTestId("console-live-facts-strip");
    const terminal = screen.getByTestId("server-console");
    expect(screen.getByTestId("online-players-count")).toHaveTextContent("3 / 20");
    expect(strip).not.toHaveTextContent(/19\.8 TPS|3 \/ 20/);

    await user.click(screen.getByRole("button", { name: "Hide Vitals" }));
    expect(screen.queryByRole("region", { name: "Server vitals and players" })).not.toBeInTheDocument();
    expect(strip).toHaveTextContent("19.8 TPS");
    expect(strip).toHaveTextContent("3 / 20");
    expect(screen.getByTestId("server-console")).toBe(terminal);

    await user.click(screen.getByRole("button", { name: "Show Vitals" }));
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("19.8");
    expect(strip).not.toHaveTextContent(/19\.8 TPS|3 \/ 20/);
    expect(screen.getByTestId("server-console")).toBe(terminal);
  });

  it("renders — for TPS Usage card when server is stopped despite metrics history", () => {
    mockData = { ...mockServer, status: "stopped" };
    mockMetricsData = [
      {
        tps: 20.0,
        players: 3,
        ram_used_mb: 1024,
        cpu_percent: 10.0,
        timestamp: "2026-08-18T19:00:00Z",
      },
    ];
    renderPage();
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("—");
  });

  it("renders — for CPU and RAM Usage cards when server is stopped despite metrics history", () => {
    mockData = { ...mockServer, status: "stopped" };
    mockMetricsData = [
      {
        tps: 20.0,
        players: 3,
        ram_used_mb: 1024,
        cpu_percent: 10.0,
        timestamp: "2026-08-18T19:00:00Z",
      },
    ];
    renderPage();
    expect(screen.getAllByText("CPU Usage").length).toBeGreaterThan(0);
    expect(screen.queryByText("10.0%")).not.toBeInTheDocument();
    expect(screen.queryByText("1.0 GB (50.0%)")).not.toBeInTheDocument();
  });

  it("renders — for TPS Usage card when running but TPS is null (unknown)", () => {
    mockData = { ...mockServer, status: "running" };
    mockMetricsData = [
      {
        tps: null,
        players: 3,
        ram_used_mb: 1024,
        cpu_percent: 10.0,
        timestamp: "2026-08-18T19:00:00Z",
      },
    ];
    renderPage();
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("—");
  });

  it("renders provisioning failure reason banner when status is provisioning_failed", () => {
    mockData = {
      ...mockServer,
      status: "provisioning_failed",
      provisioning_error: "Installer execution failed: installer exited with code 1",
    };
    renderPage();
    const banner = screen.getByTestId("provisioning-failed-banner");
    expect(banner).toBeInTheDocument();
    expect(banner).toHaveTextContent("Server Installation Failed");
    expect(banner).toHaveTextContent("Installer execution failed: installer exited with code 1");
    expect(screen.getByTestId("detail-retry-provisioning-btn")).toBeInTheDocument();
  });

  it("renders address widget with public exposure address when exposure is active", () => {
    mockData = { ...mockServer, deployment_host: "127.0.0.1", deployment_port: 25565 };
    mockExposureData = {
      desired_state: "ENABLED",
      aggregate_status: "ACTIVE",
      method: "playit",
      targets: [{ public_address: "craft.ply.gg:54321" }],
    };
    renderPage();
    expect(screen.getByText("craft.ply.gg:54321")).toBeInTheDocument();
  });

  it("renders dedicated Server Port widget with copyable port value", () => {
    mockData = { ...mockServer, port: 25577 };
    renderPage();
    const portWidget = screen.getByTestId("server-port-widget");
    expect(portWidget).toBeInTheDocument();
    expect(portWidget).toHaveTextContent("Server Port");
    expect(portWidget).toHaveTextContent("25577");
  });

  it("always renders numeric port in server-port-widget and never leaks Docker 172.x bridge IP", async () => {
    const user = userEvent.setup();
    mockData = {
      ...mockServer,
      deployment_host: "172.18.0.5",
      deployment_port: 25565,
      port: 25565,
    };
    renderPage();
    const portWidget = screen.getByTestId("server-port-widget");
    expect(portWidget).toHaveTextContent("25565");
    expect(portWidget).not.toHaveTextContent("172.18.0.5");
    expect(screen.getByTestId("vitals-join-address")).toHaveTextContent("localhost:25565");
    const copyBtn = portWidget.querySelector("button");
    expect(copyBtn).not.toBeNull();
    await user.click(copyBtn!);
    expect(copyMock).toHaveBeenCalledWith("25565", expect.any(String));
  });

  it("hides Retry Provisioning button when provisioning_retryable is false", () => {
    mockData = {
      ...mockServer,
      status: "provisioning_failed",
      provisioning_error: "Unsupported Java version",
      provisioning_retryable: false,
    };
    renderPage();
    expect(screen.getByTestId("provisioning-failed-banner")).toBeInTheDocument();
    expect(screen.queryByTestId("detail-retry-provisioning-btn")).not.toBeInTheDocument();
  });

  it("renders uptime formatted when uptime_seconds > 0", () => {
    mockRuntimeData = {
      server_id: "srv-1",
      server_name: "Test Server",
      status: "running",
      alive: true,
      pid: 1234,
      provider: "local",
      uptime_seconds: 3665, // 1h 1m
      heartbeat_age_seconds: null,
      startup_duration_seconds: null,
      restart_count: 0,
      failure_code: null,
      failure_reason: null,
      last_logs: null,
      last_exception: null,
      last_verification_timestamp: null,
      supervised: true,
      runtime_handle: null,
      provider_status: null,
      last_crash_time: null,
      port: 25565,
      port_owner: null,
      tmux_session: null,
      jvm_command: null,
      owner_conflicts: [],
      validation_chain: [],
    };
    renderPage();
    expect(screen.getByText("1h 1m")).toBeInTheDocument();
  });

  it("subscribes to metrics:<serverId> on mount", () => {
    renderPage("srv-1");
    expect(subscribeChannelsMock).toHaveBeenCalledWith(["metrics:srv-1"]);
  });

  it("unsubscribes metrics:<serverId> on unmount", () => {
    const { unmount } = renderPage("srv-1");
    unmount();
    expect(unsubscribeChannelsMock).toHaveBeenCalledWith(["metrics:srv-1"]);
  });

  it("unsubscribes old and subscribes new metrics:<serverId> when the route param changes", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/servers/srv-1"]}>
          <Routes>
            <Route path="/servers/:serverId" element={<ServerDetailPage />} />
          </Routes>
          <NavigateButton to="/servers/srv-2" label="go srv-2" />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(subscribeChannelsMock).toHaveBeenCalledWith(["metrics:srv-1"]);

    await user.click(screen.getByText("go srv-2"));
    expect(unsubscribeChannelsMock).toHaveBeenCalledWith(["metrics:srv-1"]);
    expect(subscribeChannelsMock).toHaveBeenCalledWith(["metrics:srv-2"]);
  });

  it("filters Docker bridge IP from join address while showing the real Internal IP in the Runtime Info panel", async () => {
    const user = userEvent.setup();
    mockData = {
      ...mockServer,
      provider: "docker",
      deployment_host: "172.17.0.3",
      deployment_port: 25569,
      port: 25569,
    };
    mockRuntimeData = {
      server_id: "srv-1",
      server_name: "Test Server",
      status: "running",
      alive: true,
      pid: 777,
      provider: "docker",
      uptime_seconds: 90061,
      heartbeat_age_seconds: null,
      startup_duration_seconds: null,
      restart_count: 0,
      failure_code: null,
      failure_reason: null,
      last_logs: null,
      last_exception: null,
      last_verification_timestamp: null,
      supervised: false,
      runtime_handle: "onx-srv-1",
      provider_status: "running",
      last_crash_time: null,
      port: 25569,
      port_owner: null,
      tmux_session: null,
      jvm_command: null,
      internal_ip: "172.20.0.9",
      container_id: "abcdef0123456789" + "0".repeat(48),
      java_version: "21",
      owner_conflicts: [],
      validation_chain: [],
    };
    renderPage();
    expect(screen.getByTestId("vitals-join-address")).toHaveTextContent("localhost:25569");
    await user.click(screen.getByTestId("open-runtime-info-btn"));
    const panel = screen.getByTestId("server-runtime-info-panel");
    expect(panel).toHaveTextContent("Internal IP");
    expect(panel).toHaveTextContent("172.20.0.9");
    expect(panel).not.toHaveTextContent("172.17.0.3");
  });

  it("shows Not running for live fields in the Runtime Info panel when the server is stopped", async () => {
    const user = userEvent.setup();
    mockData = { ...mockServer, status: "stopped" };
    renderPage();
    await user.click(screen.getByTestId("open-runtime-info-btn"));
    const panel = screen.getByTestId("server-runtime-info-panel");
    expect(panel).toHaveTextContent("Stopped");
    expect(panel).toHaveTextContent("Not running");
    expect(panel).not.toHaveTextContent("PID—");
  });

  it("renders page root with flex-1 min-h-0 for full-height viewport stretching", () => {
    const { container } = renderPage();
    const pageRoot = container.firstElementChild;
    expect(pageRoot?.className).toContain("flex-1");
    expect(pageRoot?.className).toContain("min-h-0");
  });

  it("hides Install Modpack action on non-modded servers and shows it on modded loaders", () => {
    mockData = { ...mockServer, server_type: "vanilla" };
    const { rerender, qc } = renderPage();
    expect(screen.queryByTestId("detail-open-modpack-wizard-btn")).not.toBeInTheDocument();
    expect(screen.getByTestId("detail-open-safe-upgrade-wizard-btn")).toBeInTheDocument();

    mockData = { ...mockServer, server_type: "fabric" };
    rerender(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1"]}>
          <Routes>
            <Route path="/servers/:serverId" element={<ServerDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("detail-open-modpack-wizard-btn")).toBeInTheDocument();
    expect(screen.getByTestId("detail-open-safe-upgrade-wizard-btn")).toBeInTheDocument();
  });

  it("navigates to Settings Change Version when Change Version is clicked", async () => {
    const user = userEvent.setup();
    renderPage("srv-1");
    const btn = screen.getByTestId("detail-open-safe-upgrade-wizard-btn");
    expect(btn).toHaveTextContent("Change Version");
    await user.click(btn);
    expect(screen.getByTestId("settings-route-target")).toHaveTextContent(
      "/servers/srv-1/settings?tab=lifecycle&action=change-version",
    );
  });

  it("acknowledges a crashed server when opening its console and clears acknowledgment when running", () => {
    mockData = {
      ...mockServer,
      status: "crashed",
      updated_at: "2026-11-28T08:00:00Z",
    };
    const { rerender, qc } = renderPage("srv-1");

    const ack = useAttentionAckStore.getState().acknowledgedByServerId["srv-1"];
    expect(ack).toMatchObject({
      status: "crashed",
      updatedAt: "2026-11-28T08:00:00Z",
    });

    mockData = {
      ...mockServer,
      status: "running",
      updated_at: "2026-11-28T08:05:00Z",
    };
    rerender(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1"]}>
          <Routes>
            <Route path="/servers/:serverId" element={<ServerDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(useAttentionAckStore.getState().acknowledgedByServerId["srv-1"]).toBeUndefined();
  });

  it("displays live CPU and RAM vitals during starting while keeping status Starting and TPS/Uptime gated", () => {
    mockData = {
      ...mockServer,
      status: "starting",
      max_memory_mb: 4096,
      uptime_seconds: 120,
    };
    mockMetricsData = [
      {
        timestamp: "2026-12-07T10:00:00Z",
        cpu_percent: 48.5,
        ram_used_mb: 1536,
        tps: 20.0,
        players: 2,
      },
    ];

    renderPage("srv-1");

    // Live CPU and RAM values render during starting
    const perfCard = screen.getByTestId("live-performance-card");
    expect(perfCard).toHaveTextContent("48.5%");
    expect(perfCard).toHaveTextContent("1.5 GB (37.5%)");

    // TPS and Uptime stay gated until status === "running"
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("—");
    expect(screen.getByTestId("server-uptime-widget")).toHaveTextContent("—");

    // Header badge stays Starting (never Online)
    expect(screen.queryByText(/• Online/i)).not.toBeInTheDocument();
  });

  it("mounts read-only ServerConsole with Compatibility Test Run badge when branch has active_test_run", () => {
    mockData = {
      ...mockServer,
      mode: "advanced",
      server_type: "paper",
      status: "stopped",
    };
    mockBranchContext = {
      branch: "upgrade-1.21.4",
      gitBacked: true,
      isMainBranch: false,
      isReadOnly: false,
      setBranch: vi.fn(),
    };

    const qc = new QueryClient({
      defaultOptions: { queries: { staleTime: Infinity, retry: false } },
    });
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
    qc.setQueryData(queryKeys.versioning.branchRuntime("srv-1", "upgrade-1.21.4"), {
      server_id: "srv-1",
      branch_name: "upgrade-1.21.4",
      runtime_status: "running",
      container_provisioned: true,
      container_name: "onx-test-test-123",
      runtime_id: "rt-test-123",
      active_commit_sha: "abc1234",
      data_template_id: null,
      allow_public_test_join: false,
      container_liveness: true,
      port_set: null,
      worktree_locked: false,
      worktree_lock_reason: null,
      active_test_run: {
        test_id: "test-123",
        container_name: "onx-test-test-123",
        status: "running",
        commit_id: "abc1234",
      },
    });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/servers/srv-1"]}>
          <Routes>
            <Route path="/servers/:serverId" element={<ServerDetailPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const consoleEl = screen.getByTestId("server-console");
    expect(consoleEl).toHaveAttribute("data-readonly", "true");
    expect(consoleEl).toHaveAttribute("data-readonly-badge", "Compatibility Test Run");
    expect(screen.getByTestId("branch-compatibility-test-badge")).toHaveTextContent(
      "Compatibility Test Run",
    );
    expect(screen.queryByTestId("branch-container-unprovisioned-state")).not.toBeInTheDocument();
    expect(screen.queryByTestId("branch-console-destroy-btn")).not.toBeInTheDocument();
  });
});
