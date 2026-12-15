import { memo, useEffect, useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { Sparkline } from "@/server_manager/components/Sparkline";
import { useClipboard } from "@/hooks/useClipboard";
import { resolveAccessAddress } from "@/server_manager/utils/accessAddress";
import { resolveJoinAddress } from "@/server_manager/components/servers/serversUtils";
import { OnlinePlayersCard } from "./OnlinePlayersCard";
import { useQuery } from "@tanstack/react-query";
import { createAuthenticatedApi, type MetricsSnapshot } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import type {
  RuntimeDiagnosticsResponse,
  ServerDetailResponse,
} from "@/server_manager/types";
import type { ServerExposureResponse } from "@/types";

export interface ServerVitalsRailProps {
  server: ServerDetailResponse;
  serverId: string;
  branch?: string;
  isBranchView: boolean;
  branchGamePort?: number | null;
  isRunning: boolean;
  isStarting?: boolean;
  isCrashed?: boolean;
  branchUptimeSeconds?: number | null;
  runtime?: RuntimeDiagnosticsResponse | null;
  metrics?: MetricsSnapshot[];
  exposure?: ServerExposureResponse | null;
  canConsole: boolean;
  onOpenRuntimeInfo: () => void;
}

function formatDetailedUptime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return "—";
  const total = Math.floor(seconds);
  const d = Math.floor(total / 86400);
  const h = Math.floor((total % 86400) / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

/**
 * Filter transient synthetic 0.0 MB RAM outlier points when surrounded by healthy
 * non-zero samples for a running container so legacy SQLite drops never create
 * misleading vertical cliffs.
 */
function sanitizeRamSeries(values: number[]): number[] {
  if (values.length < 3) return values;
  const hasHealthy = values.some((v) => v > 16);
  if (!hasHealthy) return values;
  return values.map((v, i) => {
    if (v <= 0) {
      const prev = i > 0 ? values[i - 1] : 0;
      const next = i < values.length - 1 ? values[i + 1] : 0;
      if (prev > 16 || next > 16) {
        return prev > 16 ? prev : next;
      }
    }
    return v;
  });
}

function getCpuTone(cpuPercent: number | null): {
  textClass: string;
  colorVar: string;
  fillVar: string;
} {
  if (cpuPercent == null) {
    return {
      textClass: "text-text-muted",
      colorVar: "var(--status-info)",
      fillVar: "var(--status-info-bg)",
    };
  }
  if (cpuPercent >= 90) {
    return {
      textClass: "text-status-danger",
      colorVar: "var(--status-danger)",
      fillVar: "var(--status-danger-bg)",
    };
  }
  if (cpuPercent >= 70) {
    return {
      textClass: "text-status-warning",
      colorVar: "var(--status-warning)",
      fillVar: "var(--status-warning-bg)",
    };
  }
  return {
    textClass: "text-status-info",
    colorVar: "var(--status-info)",
    fillVar: "var(--status-info-bg)",
  };
}

function getRamTone(ramPercent: number | null): {
  textClass: string;
  colorVar: string;
  fillVar: string;
} {
  if (ramPercent == null) {
    return {
      textClass: "text-text-muted",
      colorVar: "var(--status-info)",
      fillVar: "var(--status-info-bg)",
    };
  }
  if (ramPercent >= 90) {
    return {
      textClass: "text-status-danger",
      colorVar: "var(--status-danger)",
      fillVar: "var(--status-danger-bg)",
    };
  }
  if (ramPercent >= 75) {
    return {
      textClass: "text-status-warning",
      colorVar: "var(--status-warning)",
      fillVar: "var(--status-warning-bg)",
    };
  }
  return {
    textClass: "text-status-success",
    colorVar: "var(--status-success)",
    fillVar: "var(--status-success-bg)",
  };
}

function JoinCheck({ serverId, branch, address, method }: {
  serverId: string;
  branch?: string;
  address: string;
  method: ServerExposureResponse["method"];
}) {
  const check = useQuery({
    queryKey: [...queryKeys.exposure.server(serverId, branch), "join-check", method, address],
    queryFn: async () => {
      const route = await createAuthenticatedApi().getServerExposure(serverId, branch, true);
      // DNS/SRV may resolve to a different host. Match the configured route, not the resolved IP.
      if (route.method !== method || javaAddress(route) !== address) return null;
      return route.reachability ?? null;
    },
    refetchInterval: 15_000,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });
  const result = check.data;
  const failed = result?.reachable === false || result?.state === "unreachable" ||
    result?.state === "server_offline" || result?.probe_reason === "dns_lookup_failed";
  const state = check.isError || check.isPaused ? "Check unavailable"
    : check.isPending ? "Checking…"
    : failed ? "Connection broken"
    : result?.probe_reason === "dns_pending" ? "Waiting for DNS"
    : result?.reachable === true ? "Reachable" : "Not verified";
  const latency = state === "Reachable" && result?.latency_ms != null
    ? " · " + Math.round(result.latency_ms) + " ms" : "";
  return (
    <span role="status" data-testid="server-health-badge"
      title={"Minecraft status from the panel host every 15 seconds. " +
        (check.isError || check.isPaused ? "Check unavailable." : result?.summary ?? "")}
      className={"inline-flex items-center gap-1.5 text-xs font-medium " + (
        state === "Reachable" ? "text-status-success" : state === "Connection broken"
          ? "text-status-danger" : "text-text-secondary"
      )}>
      <span className="size-1.5 rounded-full bg-current" />{state}{latency}
    </span>
  );
}

function javaAddress(exposure?: ServerExposureResponse | null) {
  return exposure?.targets.find((t) => t.service_type === "java" && t.protocol === "tcp")?.public_address?.trim();
}

const LiveUptimeText = memo(function LiveUptimeText({
  baseUptimeSeconds,
  isRunning,
}: {
  baseUptimeSeconds: number;
  isRunning: boolean;
}) {
  const [tickState, setTickState] = useState<{ base: number; offset: number }>({
    base: baseUptimeSeconds,
    offset: 0,
  });

  useEffect(() => {
    if (!isRunning || baseUptimeSeconds <= 0) return;
    const timer = window.setInterval(() => {
      setTickState((prev) =>
        prev.base === baseUptimeSeconds
          ? { base: baseUptimeSeconds, offset: prev.offset + 1 }
          : { base: baseUptimeSeconds, offset: 1 },
      );
    }, 1000);
    return () => window.clearInterval(timer);
  }, [isRunning, baseUptimeSeconds]);

  const elapsedOffset = tickState.base === baseUptimeSeconds ? tickState.offset : 0;
  const liveUptimeSeconds =
    isRunning && baseUptimeSeconds > 0 ? baseUptimeSeconds + elapsedOffset : 0;

  return (
    <p className="font-mono text-sm font-bold tabular-nums text-text-primary mt-0.5">
      {liveUptimeSeconds > 0 ? formatDetailedUptime(liveUptimeSeconds) : "—"}
    </p>
  );
});

export function ServerVitalsRail({
  server,
  serverId,
  branch,
  isBranchView,
  branchGamePort,
  isRunning: running,
  isStarting: starting = !isBranchView && server.status === "starting",
  isCrashed = !isBranchView && server.status === "crashed",
  branchUptimeSeconds,
  runtime,
  metrics,
  exposure,
  canConsole,
  onOpenRuntimeInfo,
}: ServerVitalsRailProps) {
  const { copy } = useClipboard();
  const offline = isCrashed || (!isBranchView && server.status === "stopped");
  const isRunning = running && !offline;
  const isStarting = starting && !offline;

  // Live 1-second ticking uptime seeded from runtime or server detail
  const baseUptimeSeconds = !isRunning || runtime?.alive === false ? 0 : isBranchView
    ? branchUptimeSeconds || runtime?.uptime_seconds || 0
    : runtime?.uptime_seconds || server.uptime_seconds || 0;

  // Canonical Join Address (never leaks 172.17.x.x or 0.0.0.0)
  const publicAddress = (!isBranchView || isRunning || isStarting) && exposure?.desired_state === "ENABLED" && exposure.aggregate_status === "ACTIVE" ? javaAddress(exposure) : null;
  const resolvedAccess = resolveAccessAddress(server);
  const fallbackJoin = resolveJoinAddress(server);
  const joinAddress = publicAddress || (isBranchView
    ? (branchGamePort ? `localhost:${branchGamePort}` : "—")
    : resolvedAccess.address ?? fallbackJoin.address);
  const isPublicAddress = publicAddress || (!isBranchView && (resolvedAccess.kind === "playit" ||
    resolvedAccess.kind === "cloudflare" || fallbackJoin.isPublic));
  const routeFailed = exposure?.desired_state === "ENABLED" && exposure.aggregate_status === "ERROR";
  const canProbe = isRunning && publicAddress && exposure?.method !== "cloudflare_tcp" &&
    exposure?.aggregate_status !== "STARTING";

  const hidePort = exposure?.desired_state === "ENABLED"
    ? exposure.method === "playit"
    : !isBranchView && resolvedAccess.kind === "playit";
  const displayPort = isBranchView
    ? branchGamePort
      ? String(branchGamePort)
      : "Unallocated"
    : String(server.deployment_port ?? server.port);

  // Metrics & Sparklines
  // Stream live container CPU/RAM metrics during both `running` and `starting`,
  // while keeping Uptime, TPS, and Online Players strictly gated until `running`.
  const showContainerMetrics = isRunning || isStarting;
  const sortedMetrics =
    showContainerMetrics && metrics?.length
      ? [...metrics].sort((a, b) => {
          const ta = Date.parse(a.timestamp);
          const tb = Date.parse(b.timestamp);
          if (!Number.isNaN(ta) && !Number.isNaN(tb)) return ta - tb;
          return String(a.timestamp).localeCompare(String(b.timestamp));
        })
      : [];

  const currentMetric =
    sortedMetrics.length > 0 ? sortedMetrics[sortedMetrics.length - 1] : undefined;

  const rawRamData = sortedMetrics.map((m) => m.ram_used_mb);
  const ramData = sanitizeRamSeries(rawRamData);
  const cpuData = sortedMetrics.map((m) => m.cpu_percent);
  const tpsData = isRunning
    ? sortedMetrics
        .map((m) => m.tps)
        .filter((t): t is number => t != null)
    : [];

  const maxMemoryMb = server.max_memory_mb > 0 ? server.max_memory_mb : 2048;
  const effectiveRamMb =
    currentMetric && currentMetric.ram_used_mb <= 0 && ramData.length > 0
      ? ramData[ramData.length - 1]
      : currentMetric?.ram_used_mb;

  const ramPercent =
    effectiveRamMb != null && maxMemoryMb > 0
      ? Math.min(100, (effectiveRamMb / maxMemoryMb) * 100)
      : null;

  const cpuTone = getCpuTone(currentMetric?.cpu_percent ?? null);
  const ramTone = getRamTone(ramPercent);
  const hasLiveTps = isRunning && currentMetric?.tps != null;
  const conflictCount = runtime?.owner_conflicts?.length ?? 0;

  return (
    <div
      data-testid="server-vitals-grid"
      className="grid min-w-0 gap-2 lg:max-[1480px]:grid-cols-[minmax(18rem,1fr)_minmax(0,2fr)]"
    >
      {/* Card 1: Connection & Health */}
      <div
        data-testid="connection-health-card"
        className="min-w-0 rounded-xl border border-border-subtle bg-surface-card px-3 py-2 space-y-1"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 min-w-0">
          <h3 className="text-xs font-bold uppercase tracking-wider text-text-secondary flex items-center gap-1.5 min-w-0">
            <Icon name="globe" size={14} className="text-text-accent" />
            <span>{isPublicAddress ? "Public connection" : "Connection"}</span>
          </h3>
          {canProbe && exposure && publicAddress ? (
            <JoinCheck serverId={serverId} branch={branch} method={exposure.method} address={publicAddress} />
          ) : (
            <span data-testid="server-health-badge" className={"text-xs font-medium " +
              (isCrashed || (isRunning && routeFailed) ? "text-status-danger" : "text-text-muted")}>
              {isCrashed ? "Crashed" : isStarting ? "Starting" : !isRunning ? "Offline" : routeFailed ? "Connection broken"
                : exposure?.aggregate_status === "STARTING" ? "Connecting…"
                : isPublicAddress ? "Not verified" : "Local only"}
            </span>
          )}
        </div>

        {/* Join Address Row */}
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <p
              data-testid="vitals-join-address"
              className="font-mono text-xs font-bold text-text-primary truncate mt-0.5"
              title={joinAddress}
            >
              {joinAddress}
            </p>
          </div>
          {joinAddress !== "—" && (
            <button
              type="button"
              data-testid="vitals-copy-address-btn"
              onClick={() => copy(joinAddress, "Join address copied to clipboard")}
              className="shrink-0 p-1.5 rounded-md text-text-muted hover:bg-surface-hover hover:text-text-primary transition-colors cursor-pointer"
              title="Copy join address"
              aria-label="Copy join address"
            >
              <Icon name="copy" size={14} />
            </button>
          )}
        </div>

        {/* Port & Uptime 2-Column Compact Grid */}
        <div className={`grid gap-2.5 ${hidePort ? "" : "grid-cols-2"}`}>
          {!hidePort && (
            <div
              data-testid="server-port-widget"
              className="min-w-0"
            >
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-text-muted">
                  Server Port
                </span>
                {displayPort !== "Unallocated" && (
                  <button
                    type="button"
                    onClick={() => copy(displayPort, "Port copied to clipboard")}
                    className="p-0.5 rounded text-text-muted hover:text-text-primary transition-colors cursor-pointer"
                    title="Copy server port"
                    aria-label="Copy server port"
                  >
                    <Icon name="copy" size={11} />
                  </button>
                )}
              </div>
              <p className="font-mono text-sm font-bold tabular-nums text-text-primary mt-0.5">
                {displayPort}
              </p>
            </div>
          )}

          <div
            data-testid="server-uptime-widget"
            className="min-w-0"
          >
            <span className="text-[10px] font-semibold uppercase tracking-wider text-text-muted block">
              Uptime
            </span>
            <LiveUptimeText baseUptimeSeconds={baseUptimeSeconds} isRunning={isRunning} />
          </div>
        </div>

        {/* Owner Conflicts Warning if present */}
        {conflictCount > 0 && (
          <button
            type="button"
            data-testid="runtime-conflict-alert"
            onClick={onOpenRuntimeInfo}
            className="w-full flex items-center justify-between gap-2 rounded-lg border border-status-warning-border bg-status-warning-bg px-2.5 py-1.5 text-[11px] font-medium text-status-warning hover:opacity-90 transition-opacity cursor-pointer"
          >
            <span className="flex items-center gap-1.5 truncate">
              <Icon name="alert" size={12} />
              <span>
                {conflictCount} runtime ownership {conflictCount === 1 ? "conflict" : "conflicts"}
              </span>
            </span>
            <span className="shrink-0 underline">Inspect</span>
          </button>
        )}
      </div>

      {/* Card 2: Unified Live Performance Card */}
      <div
        data-testid="live-performance-card"
        className="min-w-0 rounded-xl border border-border-subtle bg-surface-card px-3 py-2 space-y-2"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 min-w-0">
          <h3 className="text-xs font-bold uppercase tracking-wider text-text-secondary flex items-center gap-1.5 min-w-0">
            <Icon name="activity" size={14} className="text-text-accent" />
            <span>Live Performance</span>
          </h3>
            <OnlinePlayersCard
              key={`${serverId}:${branch}`}
              serverId={serverId}
              branch={branch}
              isRunning={isRunning}
              livePlayersCount={isRunning ? currentMetric?.players ?? null : null}
              maxPlayers={server.max_players}
              canConsole={canConsole}
            />
        </div>

        <div className={`${currentMetric ? "grid" : "hidden"} gap-4 lg:max-[1480px]:grid-cols-3 lg:max-[1480px]:divide-x lg:max-[1480px]:divide-border-subtle lg:max-[1480px]:[&>div:not(:first-child)]:pl-4`}>
        {/* CPU Row */}
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-1 text-xs lg:max-[1480px]:flex-col lg:max-[1480px]:items-start">
            <span className="font-medium text-text-secondary flex items-center gap-1.5">
              <Icon name="cpu" size={13} className={cpuTone.textClass} />
              <span>CPU Usage</span>
            </span>
            <span className={`font-mono font-bold tabular-nums ${cpuTone.textClass}`}>
              {currentMetric ? `${currentMetric.cpu_percent.toFixed(1)}%` : "—"}
            </span>
          </div>
          <Sparkline
            data={cpuData}
            color={cpuTone.colorVar}
            fillColor={cpuTone.fillVar}
            minDomain={0}
            maxDomain={Math.max(100, ...cpuData, 100)}
            height={18}
          />
        </div>

        {/* RAM Row */}
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-1 text-xs lg:max-[1480px]:flex-col lg:max-[1480px]:items-start">
            <span className="font-medium text-text-secondary flex items-center gap-1.5">
              <Icon name="hard-drive" size={13} className={ramTone.textClass} />
              <span title={`Allocated memory: ${server.min_memory_mb}–${server.max_memory_mb} MB`}>RAM Usage</span>
            </span>
            <span className={`font-mono font-bold tabular-nums ${ramTone.textClass}`}>
              {effectiveRamMb != null
                ? ramPercent !== null
                  ? `${(effectiveRamMb / 1024).toFixed(1)} GB (${ramPercent.toFixed(1)}%)`
                  : `${(effectiveRamMb / 1024).toFixed(1)} GB`
                : "—"}
            </span>
          </div>
          <Sparkline
            data={ramData}
            color={ramTone.colorVar}
            fillColor={ramTone.fillVar}
            minDomain={0}
            maxDomain={maxMemoryMb}
            height={18}
          />
        </div>

        {/* TPS Row */}
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-1 text-xs lg:max-[1480px]:flex-col lg:max-[1480px]:items-start">
            <span className="font-medium text-text-secondary flex items-center gap-1.5">
              <Icon name="activity" size={13} className="text-status-success" />
              <span>Server TPS</span>
            </span>
            <span
              data-testid="tps-usage-value"
              className={`font-mono font-bold tabular-nums ${
                hasLiveTps
                  ? currentMetric.tps! >= 19.5
                    ? "text-status-success"
                    : currentMetric.tps! >= 16.0
                      ? "text-status-warning"
                      : "text-status-danger"
                  : "text-text-muted"
              }`}
            >
              {hasLiveTps ? `${currentMetric.tps!.toFixed(1)} TPS` : "— TPS"}
            </span>
          </div>
          <Sparkline
            data={tpsData}
            color={
              hasLiveTps && currentMetric.tps! < 16
                ? "var(--status-danger)"
                : hasLiveTps && currentMetric.tps! < 19.5
                  ? "var(--status-warning)"
                  : "var(--status-success)"
            }
            fillColor={
              hasLiveTps && currentMetric.tps! < 16
                ? "var(--status-danger-bg)"
                : hasLiveTps && currentMetric.tps! < 19.5
                  ? "var(--status-warning-bg)"
                  : "var(--status-success-bg)"
            }
            minDomain={0}
            maxDomain={20}
            height={18}
          />
        </div>
        </div>
      </div>

    </div>
  );
}
