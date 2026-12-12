import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { DashboardActivityPanel } from "./DashboardActivityPanel";
import { useActivityStore } from "@/stores/activityStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useToastStore } from "@/stores/toastStore";
import type { ServerResponse } from "@/server_manager/types";
import type { OperationDetail, OperationSummary } from "@/operations/types";
import type { HostResourceBudget } from "@/types";

const mockApi = {
  listOperations: vi.fn(),
  getOperation: vi.fn(),
  getServerActivity: vi.fn(),
};

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api");
  return {
    ...actual,
    createAuthenticatedApi: vi.fn(() => mockApi),
  };
});

const sampleServers: ServerResponse[] = [
  {
    server_id: "srv-1",
    name: "Alpha SMP",
    server_type: "paper",
    minecraft_version: "1.21.4",
    status: "running",
    group_id: "default",
    port: 25565,
    motd: "",
    max_players: 20,
    gamemode: "survival",
    difficulty: "normal",
    created_at: "",
    updated_at: "",
  },
];

function renderPanel(
  servers: ServerResponse[] = sampleServers,
  hostBudget?: HostResourceBudget | null,
) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const serverNames = Object.fromEntries(servers.map((s) => [s.server_id, s.name]));
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route
            path="/"
            element={
              <DashboardActivityPanel
                servers={servers}
                serverNames={serverNames}
                hostBudget={hostBudget}
              />
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const sampleHostBudget: HostResourceBudget = {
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
  allocations: [],
  disk_path: "/",
  disk_total_bytes: 100 * 1024 * 1024 * 1024,
  disk_used_bytes: 80 * 1024 * 1024 * 1024,
  disk_free_bytes: 20 * 1024 * 1024 * 1024,
  host_cpu_percent: 12.5,
  host_ram_used_mb: 6144,
};

describe("DashboardActivityPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useActivityStore.getState().clear();
    useOperationStore.setState({ operations: {}, activeDetailsId: null });
    useToastStore.getState().clear();
    mockApi.listOperations.mockResolvedValue([]);
    mockApi.getServerActivity.mockResolvedValue({ items: [], total: 0, limit: 5, offset: 0 });
  });

  it("renders calm honest empty state with zero fake log lines", async () => {
    renderPanel();
    expect(
      await screen.findByText(/No recent activity yet\. Server actions, backups, and tasks appear here\./i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\[SYS\]/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/\[DOCKER\]/i)).not.toBeInTheDocument();
  });

  it("renders persisted operations and opens OperationDetailsModal on click", async () => {
    const ops: OperationSummary[] = [
      {
        id: "op-42",
        type: "backup_create",
        target_type: "server",
        target_id: "srv-1",
        status: "COMPLETED",
        current_step_id: null,
        last_event_seq: 3,
        failure_code: null,
        error_message: null,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        finished_at: new Date().toISOString(),
        elapsed_ms: 1400,
      },
    ];
    const opDetail: OperationDetail = {
      ...ops[0],
      actor_id: "admin",
      idempotency_key: null,
      cancellation_requested: false,
      timeout_seconds: 120,
      steps: [],
      metadata: {},
    };

    mockApi.listOperations.mockResolvedValue(ops);
    mockApi.getOperation.mockResolvedValue(opDetail);

    renderPanel();

    const opBtn = await screen.findByRole("button", { name: /Backup Create/i });
    expect(opBtn).toBeInTheDocument();
    expect(screen.getByText("Done")).toBeInTheDocument();

    fireEvent.click(opBtn);

    await waitFor(() => {
      expect(mockApi.getOperation).toHaveBeenCalledWith("op-42");
      expect(useOperationStore.getState().activeDetailsId).toBe("op-42");
    });
  });

  it("merges persisted server activity and live WebSocket events, filters Tasks vs Events, and clears live buffer", async () => {
    mockApi.listOperations.mockResolvedValue([
      {
        id: "op-1",
        type: "modpack_install",
        target_type: "server",
        target_id: "srv-1",
        status: "RUNNING",
        current_step_id: "download",
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        finished_at: null,
        elapsed_ms: 500,
      },
    ]);
    mockApi.getServerActivity.mockResolvedValue({
      items: [
        {
          id: "act-1",
          server_id: "srv-1",
          timestamp: Date.now() / 1000 - 15,
          event_type: "ServerStartedEvent",
          actor_type: "user",
          actor_id: "u1",
          summary: "Alpha SMP started cleanly",
          details: {},
        },
      ],
      total: 1,
      limit: 5,
      offset: 0,
    });

    useActivityStore.getState().addEvent({
      event_type: "ServerConfigChangedEvent",
      server_id: "srv-1",
      name: "Alpha SMP",
      timestamp: Math.floor(Date.now() / 1000),
    });

    renderPanel();

    expect(await screen.findByText("Modpack Install")).toBeInTheDocument();
    expect(screen.getByText("Alpha SMP started cleanly")).toBeInTheDocument();
    expect(screen.getByText("Updated configuration for Alpha SMP")).toBeInTheDocument();

    // Tasks filter
    fireEvent.click(screen.getByRole("button", { name: "Tasks" }));
    expect(screen.getByText("Modpack Install")).toBeInTheDocument();
    expect(screen.queryByText("Alpha SMP started cleanly")).not.toBeInTheDocument();

    // Events filter
    fireEvent.click(screen.getByRole("button", { name: "Events" }));
    expect(screen.queryByText("Modpack Install")).not.toBeInTheDocument();
    expect(screen.getByText("Updated configuration for Alpha SMP")).toBeInTheDocument();

    // Clear both live buffer and persisted feed items
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.queryByText("Updated configuration for Alpha SMP")).not.toBeInTheDocument();
    expect(screen.queryByText("Alpha SMP started cleanly")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    expect(screen.queryByText("Modpack Install")).not.toBeInTheDocument();
    expect(
      screen.getByText(/No recent activity yet\. Server actions, backups, and tasks appear here\./i),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear" })).not.toBeInTheDocument();

    // New live events arriving after Clear still appear
    useActivityStore.getState().addEvent({
      event_type: "ServerStartedEvent",
      server_id: "srv-1",
      name: "Alpha SMP",
      timestamp: Math.floor(Date.now() / 1000) + 5,
    });
    expect(await screen.findByText("Alpha SMP came online")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear" })).toBeInTheDocument();
  });

  it("shows Clear button for persisted-only items and clears them", async () => {
    mockApi.listOperations.mockResolvedValue([
      {
        id: "op-old-1",
        type: "safe_upgrade",
        target_type: "server",
        target_id: "srv-1",
        status: "COMPLETED",
        current_step_id: null,
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date(Date.now() - 86_400_000).toISOString(),
        started_at: new Date(Date.now() - 86_400_000).toISOString(),
        finished_at: new Date(Date.now() - 86_400_000).toISOString(),
        elapsed_ms: 1000,
      },
    ]);

    renderPanel();

    expect(await screen.findByText("Safe Upgrade")).toBeInTheDocument();
    const clearBtn = screen.getByRole("button", { name: "Clear" });
    fireEvent.click(clearBtn);

    expect(screen.queryByText("Safe Upgrade")).not.toBeInTheDocument();
    expect(
      screen.getByText(/No recent activity yet\. Server actions, backups, and tasks appear here\./i),
    ).toBeInTheDocument();
  });

  it("restores cleared history via Show History and opens full history via View history", async () => {
    mockApi.listOperations.mockResolvedValue([
      {
        id: "op-history-1",
        type: "safe_upgrade",
        target_type: "server",
        target_id: "srv-1",
        status: "COMPLETED",
        current_step_id: null,
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        finished_at: new Date().toISOString(),
        elapsed_ms: 1000,
      },
    ]);

    renderPanel();

    expect(await screen.findByText("Safe Upgrade")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));

    expect(screen.queryByText("Safe Upgrade")).not.toBeInTheDocument();
    expect(screen.queryByText("Activity cleared earlier")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show History" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Show History" }));

    expect(await screen.findByText("Safe Upgrade")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show History" })).not.toBeInTheDocument();
    expect(screen.queryByText("Quick Console")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "View history" }));
    expect(await screen.findByText("Activity history")).toBeInTheDocument();
    expect(screen.getAllByText("Safe Upgrade").length).toBeGreaterThan(0);
  });

  it("caps the feed and shows every item only in the history modal", async () => {
    mockApi.listOperations.mockResolvedValue(
      Array.from({ length: 9 }, (_, i) => ({
        id: `op-cap-${i}`,
        type: `history_op_${i}`,
        target_type: "server",
        target_id: "srv-1",
        status: "COMPLETED",
        current_step_id: null,
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date(Date.now() - i * 60_000).toISOString(),
        started_at: new Date(Date.now() - i * 60_000).toISOString(),
        finished_at: new Date(Date.now() - i * 60_000).toISOString(),
        elapsed_ms: 1000,
      })),
    );

    renderPanel();

    expect(await screen.findByText("History Op 0")).toBeInTheDocument();
    expect(screen.getByText("History Op 5")).toBeInTheDocument();
    expect(screen.queryByText("History Op 6")).not.toBeInTheDocument();
    expect(screen.queryByText("History Op 8")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "View history" }));

    expect(await screen.findByText("Activity history")).toBeInTheDocument();
    expect(screen.getAllByText("History Op 8").length).toBeGreaterThan(0);
    expect(screen.getAllByText("History Op 0").length).toBeGreaterThan(1);
  });

  it("does not render Host Storage in the activity feed (storage lives on the KPI strip)", () => {
    const { unmount } = renderPanel(sampleServers, sampleHostBudget);

    expect(screen.queryByText("Host Storage")).not.toBeInTheDocument();
    expect(screen.queryByText("80% used")).not.toBeInTheDocument();
    expect(screen.queryByText(/Disk Free:/i)).not.toBeInTheDocument();
    expect(screen.queryByText("No public tunnels active")).not.toBeInTheDocument();
    expect(screen.queryByText("Quick Console")).not.toBeInTheDocument();

    unmount();
    renderPanel(sampleServers, null);
    expect(screen.queryByText("Host Storage")).not.toBeInTheDocument();
    expect(screen.queryByText("No public tunnels active")).not.toBeInTheDocument();
  });

  it("does not duplicate public addresses in an activity endpoint footer", () => {
    const endpointServers: ServerResponse[] = [
      {
        ...sampleServers[0],
        public_address: "tissues-diablo.tun.ply.gg",
      },
    ];

    renderPanel(endpointServers, sampleHostBudget);

    expect(screen.queryByText("Active Endpoints")).not.toBeInTheDocument();
    expect(screen.queryByText("tissues-diablo.tun.ply.gg")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Copy public address tissues-diablo.tun.ply.gg",
      }),
    ).not.toBeInTheDocument();
    expect(useToastStore.getState().toasts.some((t) => t.title === "Address copied")).toBe(false);
  });

  it("formats uppercase operation enums in Title Case, filters deleted-server operations, and resolves plugin hex IDs", async () => {
    mockApi.listOperations.mockResolvedValue([
      {
        id: "op-active-1",
        type: "GENERIC",
        target_type: "server",
        target_id: "srv-1",
        status: "COMPLETED",
        current_step_id: null,
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        finished_at: new Date().toISOString(),
        elapsed_ms: 800,
      },
      {
        id: "op-active-2",
        type: "SAFE_UPGRADE",
        target_type: "server",
        target_id: "srv-1",
        status: "FAILED",
        current_step_id: null,
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        finished_at: new Date().toISOString(),
        elapsed_ms: 800,
      },
      {
        id: "op-ghost-1",
        type: "MODPACK_INSTALL",
        target_type: "server",
        target_id: "deleted-srv-999",
        status: "FAILED",
        current_step_id: null,
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        created_at: new Date().toISOString(),
        started_at: new Date().toISOString(),
        finished_at: new Date().toISOString(),
        elapsed_ms: 800,
      },
    ]);
    mockApi.getServerActivity.mockResolvedValue({
      items: [
        {
          id: "act-plug-hex",
          server_id: "srv-1",
          timestamp: Date.now() / 1000 - 10,
          event_type: "plugin.disabled",
          actor_type: "user",
          actor_id: "u1",
          summary: "Plugin/mod '03b2ea67c4db450faac98f39f021b318' disabled",
          details: {
            plugin_id: "03b2ea67c4db450faac98f39f021b318",
            plugin_name: "SkinsRestorer",
          },
        },
      ],
      total: 1,
      limit: 5,
      offset: 0,
    });

    renderPanel();

    expect(await screen.findByText("Generic")).toBeInTheDocument();
    expect(screen.getByText("Safe Upgrade")).toBeInTheDocument();
    expect(screen.queryByText("Modpack Install")).not.toBeInTheDocument();
    expect(screen.getByText("Plugin/mod 'SkinsRestorer' disabled")).toBeInTheDocument();
    expect(screen.queryByText(/03b2ea67c4db450faac98f39f021b318/)).not.toBeInTheDocument();
  });

  it("links activity events to the matching server section", async () => {
    const baseSec = Math.floor(Date.now() / 1000) - 60;
    mockApi.getServerActivity.mockResolvedValue({
      items: [
        {
          id: "act-backup-link",
          server_id: "srv-1",
          timestamp: baseSec + 30,
          event_type: "backup.completed",
          actor_type: "system",
          actor_id: null,
          summary: "Backup completed",
          details: {},
        },
        {
          id: "act-exposure-link",
          server_id: "srv-1",
          timestamp: baseSec + 20,
          event_type: "exposure.changed",
          actor_type: "user",
          actor_id: "u1",
          summary: "Exposure changed",
          details: {},
        },
        {
          id: "act-start-link",
          server_id: "srv-1",
          timestamp: baseSec + 10,
          event_type: "server.started",
          actor_type: "user",
          actor_id: "u1",
          summary: "Server started",
          details: {},
        },
      ],
      total: 3,
      limit: 5,
      offset: 0,
    });

    renderPanel();

    const backupLink = await screen.findByRole("link", {
      name: /Backup completed/i,
    });
    expect(backupLink).toHaveAttribute("href", "/servers/srv-1/backups");

    const exposureLink = screen.getByRole("link", { name: /Exposure changed/i });
    expect(exposureLink).toHaveAttribute("href", "/servers/srv-1/network");

    const activityLink = screen.getByRole("link", { name: /Server started/i });
    expect(activityLink).toHaveAttribute("href", "/servers/srv-1/activity");
  });

  it("deduplicates live PascalCase WebSocket events against persisted dot-case activity logs", async () => {
    const baseSec = Math.floor(Date.now() / 1000) - 4;
    mockApi.getServerActivity.mockResolvedValue({
      items: [
        {
          id: "act-stop-1",
          server_id: "srv-1",
          timestamp: baseSec + 3,
          event_type: "server.stopped",
          actor_type: "system",
          actor_id: null,
          summary: "Server stopped",
          details: {},
        },
        {
          id: "act-stopping-1",
          server_id: "srv-1",
          timestamp: baseSec + 1,
          event_type: "server.stopping",
          actor_type: "system",
          actor_id: null,
          summary: "Server stopping",
          details: {},
        },
      ],
      total: 2,
      limit: 5,
      offset: 0,
    });

    useActivityStore.getState().addEvent({
      event_type: "ServerStoppingEvent",
      server_id: "srv-1",
      name: "Alpha SMP",
      timestamp: baseSec,
    });
    useActivityStore.getState().addEvent({
      event_type: "ServerStoppedEvent",
      server_id: "srv-1",
      name: "Alpha SMP",
      timestamp: baseSec + 2,
    });

    renderPanel();

    expect(await screen.findByText("Alpha SMP stopped")).toBeInTheDocument();
    expect(screen.getByText("Alpha SMP is stopping")).toBeInTheDocument();
    expect(screen.queryByText("Server stopped")).not.toBeInTheDocument();
    expect(screen.queryByText("Server stopping")).not.toBeInTheDocument();
  });
});
