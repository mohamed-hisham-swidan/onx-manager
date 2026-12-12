import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ServerVitalsRail } from "./ServerVitalsRail";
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

function renderRail(running = true) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ServerVitalsRail
        server={running ? server : { ...server, status: "stopped" }}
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
        exposure={null}
        healthStatus={{ server_id: "srv-1", status: "healthy" }}
        canConsole
        onOpenRuntimeInfo={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

describe("ServerVitalsRail", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not present stale healthy telemetry for a stopped server", () => {
    renderRail(false);
    expect(screen.getByTestId("connection-health-card")).toHaveTextContent("Offline");
    expect(screen.queryByText("Healthy")).not.toBeInTheDocument();
  });

  it("spreads below-console cards across columns only under the wide breakpoint", () => {
    renderRail();
    const grid = screen.getByTestId("server-vitals-grid");
    expect(grid.className).toContain("md:max-[1480px]:grid-cols-2");
    expect(grid.className).toContain("lg:max-[1480px]:grid-cols-3");
  });

  it("formats server TPS with its unit and avoids tick-rate wording", () => {
    renderRail();
    expect(screen.getByText("Server TPS")).toBeInTheDocument();
    expect(screen.getByTestId("tps-usage-value")).toHaveTextContent("19.8 TPS");
    expect(screen.queryByText(/tick rate/i)).not.toBeInTheDocument();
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
});
