import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerVitalsRail } from "./ServerVitalsRail";
import type { ServerExposureResponse } from "@/types";
import type {
  RuntimeDiagnosticsResponse,
  ServerDetailResponse,
} from "@/server_manager/types";

const server = {
  server_id: "srv-1",
  name: "Survival",
  status: "running",
  port: 25565,
  deployment_port: 25565,
  min_memory_mb: 1024,
  max_memory_mb: 2048,
  max_players: 20,
  uptime_seconds: 65,
} as unknown as ServerDetailResponse;

const runtime = {
  uptime_seconds: 65,
  owner_conflicts: [],
} as unknown as RuntimeDiagnosticsResponse;

const probe = vi.hoisted(() => vi.fn());
vi.mock("@/services/api", () => ({ createAuthenticatedApi: () => ({ getServerExposure: probe }) }));
const route = {
  desired_state: "ENABLED", aggregate_status: "ACTIVE", method: "playit",
  targets: [
    { service_type: "voice", protocol: "udp", public_address: "voice.example.org" },
    { service_type: "java", protocol: "tcp", public_address: "game.example.org" },
  ],
} as ServerExposureResponse;

function renderRail(running = true, exposure: typeof route | null = null, crashed = false) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ServerVitalsRail
        server={crashed ? { ...server, status: "crashed" } : running ? server : { ...server, status: "stopped" }}
        serverId="srv-1"
        isBranchView={false}
        isRunning={running}
        runtime={runtime}
        metrics={[
          {
            timestamp: "2026-08-18T19:00:00Z",
            cpu_percent: 12.5,
            ram_used_mb: 1024,
            tps: 19.8,
            players: 3,
          },
        ]}
        exposure={exposure}
        canConsole
        onOpenRuntimeInfo={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

function renderBranchRail({
  running = true,
  starting = false,
  branchUptimeSeconds = 125,
  branchGamePort = 25600,
}: {
  running?: boolean;
  starting?: boolean;
  branchUptimeSeconds?: number;
  branchGamePort?: number | null;
} = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ServerVitalsRail
        server={{ ...server, status: starting ? "starting" : "stopped" }}
        serverId="srv-1"
        branch="dev"
        isBranchView
        branchGamePort={branchGamePort}
        isRunning={running}
        isStarting={starting}
        branchUptimeSeconds={branchUptimeSeconds}
        runtime={{ uptime_seconds: 999, owner_conflicts: [] } as unknown as RuntimeDiagnosticsResponse}
        metrics={[
          {
            timestamp: "2026-08-18T19:00:00Z",
            cpu_percent: 12.5,
            ram_used_mb: 1024,
            tps: 19.8,
            players: 3,
          },
        ]}
        exposure={null}
        canConsole
        onOpenRuntimeInfo={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

describe("ServerVitalsRail", () => {
  afterEach(() => {
    vi.useRealTimers();
    probe.mockReset();
  });

  it("ignores stale live metrics and never probes a crashed main route", () => {
    renderRail(true, route, true);
    expect(probe).not.toHaveBeenCalled();
    expect(screen.getByTestId("server-health-badge")).toHaveTextContent("Crashed");
    expect(screen.getByTestId("server-uptime-widget")).toHaveTextContent("—");
    expect(screen.queryByText(/Connection broken|19.8 TPS|12.5%|1.0 GB/)).not.toBeInTheDocument();
  });

  it("does not present stale healthy telemetry for a stopped server", () => {
    renderRail(false, route);
    expect(probe).not.toHaveBeenCalled();
    expect(screen.getByTestId("connection-health-card")).toHaveTextContent("Offline");
    expect(screen.queryByText("Healthy")).not.toBeInTheDocument();
  });

  it("keeps the roster inside performance and never certifies an untested local address", () => {
    renderRail();
    expect(screen.getByTestId("live-performance-card")).toContainElement(screen.getByTestId("online-players-count"));
    expect(screen.getByTestId("server-health-badge")).toHaveTextContent("Local only");
    expect(probe).not.toHaveBeenCalled();
  });

  it("checks the Java address every 15 seconds, clears stale success and recovers", async () => {
    vi.useFakeTimers();
    const ok = { ...route, reachability: { reachable: true, latency_ms: 27 } };
    probe.mockResolvedValueOnce(ok)
      .mockResolvedValueOnce({ ...route, reachability: { reachable: false } })
      .mockResolvedValueOnce({ ...route, reachability: { probe_reason: "dns_lookup_failed" } })
      .mockRejectedValueOnce(new Error("panel unavailable"))
      .mockResolvedValueOnce(ok);
    const { unmount } = renderRail(true, route);
    const advance = async (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    expect(screen.getByTestId("vitals-join-address")).toHaveTextContent("game.example.org");
    expect(probe).toHaveBeenCalledWith("srv-1", undefined, true);
    const badge = screen.getByTestId("server-health-badge");
    expect(badge).toHaveTextContent("Checking");
    await advance(14999);
    expect(probe).toHaveBeenCalledTimes(1);
    expect(badge).toHaveTextContent("Reachable · 27 ms");
    await advance(11);
    expect(probe).toHaveBeenCalledTimes(2);
    expect(badge).toHaveTextContent("Connection broken");
    await advance(15000);
    expect(badge).toHaveTextContent("Connection broken");
    await advance(15000);
    expect(badge).toHaveTextContent("Check unavailable");
    await advance(15000);
    expect(badge).toHaveTextContent("Reachable");
    unmount();
    await advance(15000);
    expect(probe).toHaveBeenCalledTimes(5);
  });

  it("hides the Server Port widget for an enabled PlayIt route but keeps uptime", () => {
    renderRail(true, route);
    expect(screen.queryByTestId("server-port-widget")).not.toBeInTheDocument();
    expect(screen.queryByText("Server Port")).not.toBeInTheDocument();
    expect(screen.getByTestId("server-uptime-widget")).toBeInTheDocument();
  });

  it("keeps the Server Port widget visible for an enabled port-forward route", () => {
    renderRail(true, { ...route, method: "port_forward" });
    const portWidget = screen.getByTestId("server-port-widget");
    expect(portWidget).toHaveTextContent("Server Port");
    expect(portWidget).toHaveTextContent("25565");
  });

  it("keeps the Server Port widget visible for a local server with no exposure route", () => {
    renderRail(true, null);
    const portWidget = screen.getByTestId("server-port-widget");
    expect(portWidget).toHaveTextContent("Server Port");
    expect(portWidget).toHaveTextContent("25565");
    expect(screen.getByTestId("server-uptime-widget")).toBeInTheDocument();
  });

  it("formats server TPS with its unit and avoids tick-rate wording", () => {
    renderRail();
    expect(screen.getByText("Server TPS")).toBeInTheDocument();
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("19.8 TPS");
    expect(screen.queryByText(/tick rate/i)).not.toBeInTheDocument();
  });

  it("shows live branch uptime, TPS, players and branch port while running", () => {
    renderBranchRail();
    expect(screen.getByTestId("server-uptime-widget")).toHaveTextContent("2m 5s");
    expect(screen.getByTestId("online-players-count")).toHaveTextContent("3 / 20");
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("19.8 TPS");
    expect(screen.getByTestId("vitals-join-address")).toHaveTextContent("localhost:25600");
    expect(screen.getByTestId("server-port-widget")).toHaveTextContent("25600");
    expect(screen.getByTestId("server-port-widget")).not.toHaveTextContent("25565");
  });

  it("shows branch CPU and RAM while starting without live TPS, players or uptime", () => {
    renderBranchRail({ running: false, starting: true });
    expect(screen.getByText("12.5%")).toBeInTheDocument();
    expect(screen.getByText("1.0 GB (50.0%)")).toBeInTheDocument();
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("— TPS");
    expect(screen.getByTestId("online-players-count")).toHaveTextContent("—");
    expect(screen.getByTestId("server-uptime-widget")).toHaveTextContent("—");
    expect(screen.getByTestId("server-health-badge")).toHaveTextContent("Starting");
  });

  it("shows no live branch metrics or port while stopped and unprovisioned", () => {
    renderBranchRail({ running: false, branchGamePort: null });
    expect(screen.getByTestId("server-port-widget")).toHaveTextContent("Unallocated");
    expect(screen.getByTestId("vitals-join-address")).toHaveTextContent("—");
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("— TPS");
    expect(screen.getByTestId("online-players-count")).toHaveTextContent("—");
  });

  it("falls back to runtime uptime when branch uptime_seconds is 0", () => {
    renderBranchRail({ running: true, branchUptimeSeconds: 0 });
    expect(screen.getByTestId("server-uptime-widget")).toHaveTextContent("16m 39s");
  });

  it("ticks uptime each second without remounting the surrounding cards", async () => {
    vi.useFakeTimers();
    renderRail();

    const uptimeWidget = screen.getByTestId("server-uptime-widget");
    const connectionCard = screen.getByTestId("connection-health-card");
    expect(uptimeWidget).toHaveTextContent("1m 5s");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });

    expect(screen.getByTestId("server-uptime-widget")).toHaveTextContent("1m 7s");
    expect(screen.getByTestId("connection-health-card")).toBe(connectionCard);
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("19.8 TPS");
  });

  it("renders CPU and RAM sparklines with clear vertical movement instead of flat bottom lines", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { container } = render(
      <QueryClientProvider client={queryClient}>
        <ServerVitalsRail
          server={{ ...server, max_memory_mb: 4096 }}
          serverId="srv-1"
          isBranchView={false}
          isRunning
          runtime={runtime}
          metrics={[
            { timestamp: "2026-08-18T19:00:00Z", cpu_percent: 18.0, ram_used_mb: 1200, tps: 20.0, players: 2 },
            { timestamp: "2026-08-18T19:00:02Z", cpu_percent: 32.0, ram_used_mb: 1450, tps: 19.9, players: 2 },
            { timestamp: "2026-08-18T19:00:04Z", cpu_percent: 21.0, ram_used_mb: 1320, tps: 20.0, players: 2 },
            { timestamp: "2026-08-18T19:00:06Z", cpu_percent: 25.4, ram_used_mb: 1540, tps: 19.8, players: 2 },
          ]}
          exposure={null}
          canConsole
          onOpenRuntimeInfo={vi.fn()}
        />
      </QueryClientProvider>,
    );

    const card = screen.getByTestId("live-performance-card");
    const svgs = Array.from(card.querySelectorAll("svg")).filter((svg) => svg.querySelector("polyline"));
    expect(svgs.length).toBe(3);

    const [cpuSvg, ramSvg] = svgs;
    expect(Number(cpuSvg.getAttribute("height"))).toBeGreaterThanOrEqual(32);
    expect(Number(ramSvg.getAttribute("height"))).toBeGreaterThanOrEqual(32);

    const getVerticalTravel = (svg: SVGSVGElement) => {
      const points = (svg.querySelector("polyline")?.getAttribute("points") ?? "")
        .trim()
        .split(/\s+/)
        .map((pair) => Number(pair.split(",")[1]));
      return Math.max(...points) - Math.min(...points);
    };

    // Previously ~2px on an 18px-tall [0,100] / [0,4096] chart; now must be clearly visible (>16px)
    expect(getVerticalTravel(cpuSvg)).toBeGreaterThan(16);
    expect(getVerticalTravel(ramSvg)).toBeGreaterThan(16);
    expect(container).toBeTruthy();
  });
});
