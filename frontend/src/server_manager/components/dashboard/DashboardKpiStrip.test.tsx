import { describe, it, expect } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { DashboardKpiStrip } from "./DashboardKpiStrip";
import type { HostTelemetryMetrics, ServerStatusCounts } from "@/server_manager/utils/telemetryAdapter";
import type { HostResourceBudget } from "@/types";

const GiB = 1024 * 1024 * 1024;

const diskBudget: HostResourceBudget = {
  total_ram_mb: 16384,
  os_reserve_ram_mb: 0,
  allocatable_ram_mb: 12288,
  allocated_ram_mb: 4096,
  available_ram_mb: 8192,
  total_cpus: 8,
  reserved_cpus: 0,
  allocatable_cpus: 6,
  allocated_cpus: 2,
  available_cpus: 4,
  profile: "local",
  ram_reserve_override_mb: 0,
  cpu_reserve_override: 0,
  allocations: [],
  disk_total_bytes: 100 * GiB,
  disk_used_bytes: 60 * GiB,
  disk_free_bytes: 40 * GiB,
};

const baseCounts: ServerStatusCounts = {
  onlineCount: 1,
  offlineCount: 1,
  crashedCount: 1,
  startingCount: 0,
  stoppingCount: 0,
  pendingUpgradeCount: 0,
  attentionCount: 1,
};

const baseTelemetry: HostTelemetryMetrics = {
  onlinePlayers: 4,
  maxPlayers: 20,
  tpsAvg: 19.6,
  cpuPercent: 41.2,
  cpuHistory: [20, 35, 41.2],
  liveRssMb: 2048,
  liveRssGb: 2.0,
  activeAllocatedMb: 4096,
  activeAllocatedGb: 4.0,
  allocatableRamMb: 12288,
  allocatableRamGb: 12.0,
  availableRamMb: 8192,
  availableRamGb: 8.0,
  hostCpuPercent: null,
  hostRamUsedMb: null,
  hostTotalRamMb: null,
  liveRssOfAllocatedPct: 50,
  backupTotalBytes: 2 * 1024 * 1024 * 1024,
  backupCompletedCount: 3,
  backupFailedCount: 1,
  backupTotalCount: 4,
  lastBackupRelative: "2h ago",
  activeSchedulesCount: 2,
};

describe("DashboardKpiStrip", () => {
  it("renders honest CPU, consistent free RAM, real backup metrics, and semantic sparkline", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={baseCounts}
          totalServers={3}
          telemetry={baseTelemetry}
          healthDashboard={{
            total_servers: 3,
            healthy: 1,
            warning: 1,
            critical: 1,
            broken: 0,
            unknown: 0,
            pending: 0,
            servers: [],
          }}
        />
      </MemoryRouter>,
    );

    const fleet = screen.getByRole("region", { name: "Fleet and Players" });
    expect(within(fleet).getByText("1 / 3")).toBeInTheDocument();
    expect(within(fleet).getByText("4 / 20 players")).toBeInTheDocument();
    expect(within(fleet).getByText("2 health warn")).toBeInTheDocument();

    const compute = screen.getByRole("region", { name: "CPU & TPS" });
    expect(within(compute).getByText("Server CPU")).toBeInTheDocument();
    expect(within(compute).getByText(/Host —/)).toBeInTheDocument();
    expect(within(compute).getByText("41.2%")).toBeInTheDocument();
    expect(within(compute).getByText("Avg TPS")).toBeInTheDocument();
    expect(within(compute).queryByText(/tickrate/i)).not.toBeInTheDocument();
    expect(within(compute).getByText("19.6 TPS")).toBeInTheDocument();
    const sparkline = within(compute).getByRole("img", { name: "Server CPU trend sparkline" });
    expect(sparkline).toBeInTheDocument();
    expect(sparkline.getAttribute("class")).toContain("text-accent-primary");
    const linePath = sparkline.querySelectorAll("path")[1]?.getAttribute("d") ?? "";
    const yCoords = [...linePath.matchAll(/[ML] [\d.]+ ([\d.]+)/g)].map((match) =>
      Number(match[1]),
    );
    expect(new Set(yCoords).size).toBeGreaterThan(1);
    expect(compute.innerHTML).not.toMatch(/\b(?:bg|text|border)-(?:gray|slate|zinc|red|green|blue|amber)-\d+/);

    const mem = screen.getByRole("region", { name: "Memory and Capacity" });
    expect(within(mem).getByText("Host Memory")).toBeInTheDocument();
    expect(within(mem).getByText("Unavailable")).toBeInTheDocument();
    expect(within(mem).getByText("Servers use 2.0 GB")).toBeInTheDocument();
    expect(within(mem).getByTitle("4.0 GB allocated / 12.0 GB budget")).toBeInTheDocument();

    const backups = screen.getByRole("region", { name: "Backups and Schedules" });
    expect(within(backups).getByText("2.0 GB")).toBeInTheDocument();
    expect(within(backups).getByText("3 saved")).toBeInTheDocument();
    expect(within(backups).getByRole("link", { name: "Backups" })).toHaveAttribute(
      "href",
      "/backups",
    );
    expect(within(backups).getByRole("link", { name: "2 scheduled" })).toHaveAttribute(
      "href",
      "/backups?tab=schedules",
    );
    expect(within(backups).getByText("Last: 2h ago")).toBeInTheDocument();
    expect(
      within(backups).queryByRole("progressbar", { name: "Backup completion ratio" }),
    ).not.toBeInTheDocument();
    expect(backups.querySelector('[class*="bg-status-success"]')).toBeNull();
    expect(backups.querySelector('[class*="bg-status-danger"]')).toBeNull();
  });

  it("renders clean backup data with no status bar when all backups are completed", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={baseCounts}
          totalServers={3}
          telemetry={{
            ...baseTelemetry,
            backupCompletedCount: 4,
            backupFailedCount: 0,
            backupTotalCount: 4,
          }}
        />
      </MemoryRouter>,
    );

    const backups = screen.getByRole("region", { name: "Backups and Schedules" });
    expect(within(backups).getByText("4 saved")).toBeInTheDocument();
    expect(within(backups).queryByText("All snapshots completed")).not.toBeInTheDocument();
    expect(
      within(backups).queryByRole("progressbar", { name: "Backup completion ratio" }),
    ).not.toBeInTheDocument();
    expect(backups.querySelector('[class*="bg-status-success"]')).toBeNull();
    expect(backups.querySelector('[class*="bg-status-danger"]')).toBeNull();
  });

  it("folds pending upgrades into the fleet attention count", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={{
            ...baseCounts,
            onlineCount: 1,
            offlineCount: 1,
            crashedCount: 1,
            pendingUpgradeCount: 1,
            attentionCount: 2,
          }}
          totalServers={3}
          telemetry={baseTelemetry}
        />
      </MemoryRouter>,
    );

    const fleet = screen.getByRole("region", { name: "Fleet and Players" });
    expect(within(fleet).getByText("2 Attention")).toBeInTheDocument();
  });

  it("shows honest host CPU and host RAM when every server is offline", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={{
            ...baseCounts,
            onlineCount: 0,
            offlineCount: 2,
            crashedCount: 1,
            attentionCount: 1,
          }}
          totalServers={3}
          telemetry={{
            ...baseTelemetry,
            cpuPercent: 0,
            cpuHistory: [],
            hostCpuPercent: 23.4,
            hostRamUsedMb: 6144,
            hostTotalRamMb: 16384,
          }}
        />
      </MemoryRouter>,
    );

    const compute = screen.getByRole("region", { name: "CPU & TPS" });
    expect(within(compute).getByText("Server CPU")).toBeInTheDocument();
    expect(within(compute).getByText(/Host 23\.4%/)).toBeInTheDocument();
    expect(within(compute).getAllByText("Idle").length).toBeGreaterThan(0);
    expect(within(compute).queryByRole("img", { name: "Server CPU trend sparkline" })).not.toBeInTheDocument();

    const mem = screen.getByRole("region", { name: "Memory and Capacity" });
    expect(within(mem).getByText("Host Memory")).toBeInTheDocument();
    expect(within(mem).getByText("6.0 GB")).toBeInTheDocument();
    expect(within(mem).getByText(/16\.0 GB/)).toBeInTheDocument();
    expect(within(mem).getByText("Servers use 2.0 GB")).toBeInTheDocument();
    expect(within(mem).getByTitle("4.0 GB allocated / 12.0 GB budget")).toBeInTheDocument();
  });

  it("degrades gracefully without host budget data and never renders NaN", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={{
            ...baseCounts,
            onlineCount: 0,
            offlineCount: 2,
            crashedCount: 1,
            attentionCount: 1,
          }}
          totalServers={3}
          telemetry={{
            ...baseTelemetry,
            cpuPercent: 0,
            cpuHistory: [],
            liveRssMb: 0,
            activeAllocatedMb: 0,
            allocatableRamMb: null,
            availableRamMb: null,
            hostCpuPercent: null,
            hostRamUsedMb: null,
            hostTotalRamMb: null,
          }}
        />
      </MemoryRouter>,
    );

    const compute = screen.getByRole("region", { name: "CPU & TPS" });
    expect(within(compute).getByText("Server CPU")).toBeInTheDocument();
    expect(within(compute).getByText(/Host —/)).toBeInTheDocument();
    expect(within(compute).getAllByText("Idle").length).toBeGreaterThan(0);

    const mem = screen.getByRole("region", { name: "Memory and Capacity" });
    expect(within(mem).getByText("Host Memory")).toBeInTheDocument();
    expect(within(mem).getByText("Unavailable")).toBeInTheDocument();
    expect(within(mem).getByText("Servers use 0.0 GB")).toBeInTheDocument();
    expect(within(mem).getByTitle("0.0 GB allocated")).toBeInTheDocument();
    expect(screen.queryByText(/NaN/i)).not.toBeInTheDocument();
  });

  it("renders Collecting baseline instead of fabricated chart points when fewer than 2 samples exist", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={baseCounts}
          totalServers={3}
          telemetry={{ ...baseTelemetry, cpuHistory: [12.4] }}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText("Collecting...")).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "Server CPU trend sparkline" })).not.toBeInTheDocument();
  });

  it("bounds the fleet CPU headline and uses a responsive equal-height grid", () => {
    const { container } = render(
      <MemoryRouter>
        <DashboardKpiStrip
          counts={{ ...baseCounts, onlineCount: 3, offlineCount: 0 }}
          totalServers={3}
          telemetry={{ ...baseTelemetry, cpuPercent: 240, cpuHistory: [80, 80] }}
        />
      </MemoryRouter>,
    );

    const compute = screen.getByRole("region", { name: "CPU & TPS" });
    expect(within(compute).getByText("100.0%")).toBeInTheDocument();
    expect(within(compute).queryByText("240.0%")).not.toBeInTheDocument();
    expect(
      within(compute).queryByRole("img", { name: "Server CPU trend sparkline" }),
    ).not.toBeInTheDocument();

    const grid = container.querySelector('[class*="lg:grid-cols-4"]');
    expect(grid).not.toBeNull();
    expect(grid?.className).toContain("sm:grid-cols-2");
    expect(grid?.className).toContain("gap-px");
    expect(grid?.className).not.toContain("@[1120px]");
    expect(screen.getByRole("region", { name: "Fleet and Players" }).className).toContain("min-w-0");
    expect(container.innerHTML).not.toContain("transition-all");
    expect(screen.queryByRole("region", { name: "Host Storage" })).not.toBeInTheDocument();
  });

  it("shows Host Storage on the KPI strip when disk capacity is valid", () => {
    const { container } = render(
      <MemoryRouter>
        <DashboardKpiStrip
          hostBudget={diskBudget}
          counts={baseCounts}
          totalServers={3}
          telemetry={baseTelemetry}
        />
      </MemoryRouter>,
    );

    const storage = screen.getByRole("region", { name: "Host Storage" });
    expect(within(storage).getByText("40.0 GB")).toBeInTheDocument();
    expect(within(storage).getByText(/free/)).toBeInTheDocument();
    expect(within(storage).getByText(/100\.0 GB total/)).toBeInTheDocument();
    expect(container.querySelector('[class*="lg:grid-cols-[1.25fr"]')).not.toBeNull();
    expect(storage.innerHTML).not.toMatch(/\b(?:bg|text|border)-(?:gray|slate|zinc|red|green|blue|amber)-\d+/);
  });

  it("derives disk used from total minus free and omits storage for invalid capacity", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          hostBudget={{ ...diskBudget, disk_used_bytes: null, disk_free_bytes: 40 * GiB }}
          counts={baseCounts}
          totalServers={3}
          telemetry={baseTelemetry}
        />
      </MemoryRouter>,
    );
    expect(screen.getByRole("region", { name: "Host Storage" })).toBeInTheDocument();
    expect(screen.getByText("40.0 GB")).toBeInTheDocument();
  });

  it("omits Host Storage when used exceeds total instead of rendering NaN", () => {
    render(
      <MemoryRouter>
        <DashboardKpiStrip
          hostBudget={{ ...diskBudget, disk_used_bytes: 120 * GiB }}
          counts={baseCounts}
          totalServers={3}
          telemetry={baseTelemetry}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("region", { name: "Host Storage" })).not.toBeInTheDocument();
    expect(screen.queryByText(/NaN/i)).not.toBeInTheDocument();
  });
});
