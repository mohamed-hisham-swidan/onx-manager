import { useId } from "react";
import { Link } from "react-router-dom";
import { Icon } from "@/components/ui/Icon";
import { formatBytes } from "@/server_manager/utils/format";
import { formatMemoryMb } from "@/server_manager/components/servers/serversUtils";
import {
  formatRamGb,
  type HostTelemetryMetrics,
  type ServerStatusCounts,
} from "@/server_manager/utils/telemetryAdapter";
import type { ServerResponse } from "@/server_manager/types";
import type { HealthDashboardResponse } from "@/types";

export interface DashboardKpiStripProps {
  counts: ServerStatusCounts;
  totalServers: number;
  telemetry: HostTelemetryMetrics;
  healthDashboard?: HealthDashboardResponse | null;
  activeServerIds?: Set<string>;
  servers?: ServerResponse[];
}

function getTpsToneClass(tps: number | null): string {
  if (tps === null) return "bg-surface-muted text-text-muted";
  if (tps >= 18) return "bg-status-success-bg text-status-success";
  if (tps >= 15) return "bg-status-warning-bg text-status-warning";
  return "bg-status-danger-bg text-status-danger";
}

function CpuSparkline({ points, isCollecting }: { points: number[]; isCollecting: boolean }) {
  const gradId = useId().replace(/:/g, "-");
  const width = 120;
  const height = 32;

  if (points.length < 2) {
    return (
      <div className="flex items-center gap-2 py-0.5">
        <svg
          viewBox={`0 0 ${width} ${height}`}
          className="h-7 w-full text-text-muted"
          aria-hidden="true"
        >
          <line
            x1="0"
            y1={height - 6}
            x2={width}
            y2={height - 6}
            stroke="currentColor"
            strokeOpacity="0.28"
            strokeWidth="1.5"
            strokeDasharray="3 3"
          />
        </svg>
        {isCollecting && (
          <span className="shrink-0 text-[10px] font-medium text-text-muted whitespace-nowrap">
            Collecting...
          </span>
        )}
      </div>
    );
  }

  const stepX = width / Math.max(1, points.length - 1);
  const coords = points.map((val, idx) => {
    const x = Math.round(idx * stepX * 10) / 10;
    const clamped = Math.min(100, Math.max(0, val));
    const y = Math.round((height - 4 - (clamped / 100) * (height - 8)) * 10) / 10;
    return { x, y };
  });

  const linePath = coords
    .map((pt, idx) => `${idx === 0 ? "M" : "L"} ${pt.x} ${pt.y}`)
    .join(" ");
  const areaPath = `${linePath} L ${coords[coords.length - 1].x} ${height} L 0 ${height} Z`;

  return (
    <svg
      viewBox={`0 0 ${width} ${height}`}
      preserveAspectRatio="none"
      className="h-7 w-full text-accent-primary overflow-visible"
      role="img"
      aria-label="Server CPU trend sparkline"
    >
      <defs>
        <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="currentColor" stopOpacity="0.28" />
          <stop offset="100%" stopColor="currentColor" stopOpacity="0.02" />
        </linearGradient>
      </defs>
      <path d={areaPath} fill={`url(#${gradId})`} />
      <path
        d={linePath}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function DashboardKpiStrip({
  counts,
  totalServers,
  telemetry,
  healthDashboard,
  activeServerIds,
  servers,
}: DashboardKpiStripProps) {
  const safeTotal = Math.max(1, totalServers);
  const onlinePct = (counts.onlineCount / safeTotal) * 100;
  const attentionPct = (counts.attentionCount / safeTotal) * 100;

  const backupSafeTotal = Math.max(1, telemetry.backupTotalCount);
  const backupSuccessPct = (telemetry.backupCompletedCount / backupSafeTotal) * 100;
  const backupFailedPct = (telemetry.backupFailedCount / backupSafeTotal) * 100;
  const hasBackups = telemetry.backupTotalCount > 0;
  const allBackupsCompleted =
    hasBackups && telemetry.backupCompletedCount === telemetry.backupTotalCount;
  const showBackupRatioBar = hasBackups && telemetry.backupCompletedCount < telemetry.backupTotalCount;

  const hasAllocatableCapacity =
    telemetry.allocatableRamMb !== null && telemetry.allocatableRamMb > 0;
  const allocatedPct = hasAllocatableCapacity
    ? Math.min(
        100,
        Math.max(
          0,
          Math.round((telemetry.activeAllocatedMb / telemetry.allocatableRamMb!) * 100),
        ),
      )
    : 0;

  const hasRunningServers = counts.onlineCount > 0;
  const showHostCpu = !hasRunningServers && telemetry.hostCpuPercent !== null;
  const hostCpuValue = showHostCpu ? telemetry.hostCpuPercent! : telemetry.cpuPercent;
  const safeCpuValue = Number.isFinite(hostCpuValue) ? hostCpuValue : 0;

  const showHostRam =
    !hasRunningServers &&
    telemetry.hostRamUsedMb !== null &&
    telemetry.hostTotalRamMb !== null &&
    telemetry.hostTotalRamMb > 0;
  const hostRamUsedPct = showHostRam
    ? Math.min(
        100,
        Math.max(
          0,
          Math.round((telemetry.hostRamUsedMb! / telemetry.hostTotalRamMb!) * 100),
        ),
      )
    : 0;

  const serverById = servers ? new Map(servers.map((s) => [s.server_id, s])) : null;
  const healthAlertsCount =
    healthDashboard?.servers && healthDashboard.servers.length > 0 && (serverById || activeServerIds)
      ? healthDashboard.servers.filter((entry) => {
          if (entry.status !== "warning" && entry.status !== "critical") return false;
          if (serverById) {
            const srv = serverById.get(entry.server_id);
            if (!srv) return false;
            return srv.status !== "stopped" && srv.status !== "created" && srv.status !== "stopping";
          }
          return Boolean(activeServerIds?.has(entry.server_id));
        }).length
      : (healthDashboard?.warning ?? 0) + (healthDashboard?.critical ?? 0);

  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
      {/* Card 1: Fleet & Players */}
      <section
        aria-label="Fleet and Players"
        className="flex flex-col justify-between rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3 min-w-0 overflow-hidden"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs font-semibold text-text-secondary truncate">
            Fleet &amp; Players
          </span>
          <span className="inline-flex h-6 items-center gap-1 rounded-full bg-surface-muted px-2 text-[11px] font-mono tabular-nums text-text-secondary whitespace-nowrap shrink-0">
            <Icon name="users" size={11} className="text-text-muted shrink-0" />
            {counts.onlineCount > 0
              ? `${telemetry.onlinePlayers} / ${telemetry.maxPlayers} players`
              : "Idle"}
          </span>
        </div>

        <div className="flex items-baseline justify-between gap-2">
          <div className="text-xl 2xl:text-2xl font-semibold tracking-tight text-text-primary font-mono tabular-nums whitespace-nowrap shrink-0">
            {counts.onlineCount} / {totalServers}
            <span className="ml-1.5 text-xs font-sans font-normal text-text-muted">
              online
            </span>
          </div>
          {healthAlertsCount > 0 && (
            <span className="inline-flex items-center gap-1 rounded-full bg-status-warning-bg px-2 py-0.5 text-[10px] font-semibold text-status-warning whitespace-nowrap">
              {healthAlertsCount} health warn
            </span>
          )}
        </div>

        <div className="h-2 w-full overflow-hidden rounded-full bg-surface-muted flex">
          {onlinePct > 0 && (
            <div
              className="h-full bg-status-success transition-all duration-300"
              style={{ width: `${onlinePct}%` }}
            />
          )}
          {attentionPct > 0 && (
            <div
              className="h-full bg-status-danger transition-all duration-300"
              style={{ width: `${attentionPct}%` }}
            />
          )}
        </div>

        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
          <Link
            to="/servers?status=running"
            className="font-medium text-text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus rounded whitespace-nowrap"
          >
            {counts.onlineCount} Online
          </Link>
          <Link
            to="/servers?status=stopped"
            className="text-text-muted hover:text-text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus rounded whitespace-nowrap"
          >
            {counts.offlineCount} Offline
          </Link>
          <Link
            to="/servers?status=attention"
            className={`hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus rounded whitespace-nowrap ${
              counts.attentionCount > 0
                ? "font-semibold text-status-danger"
                : "text-text-muted hover:text-text-primary"
            }`}
          >
            {counts.attentionCount} Attention
          </Link>
        </div>
      </section>

      <section
        aria-label="CPU & TPS"
        className="flex min-w-0 flex-col justify-between gap-2.5 rounded-xl border border-border-subtle bg-surface-card p-4"
      >
        <h2 className="text-xs font-semibold text-text-secondary">CPU &amp; TPS</h2>

        <dl className="grid grid-cols-2 divide-x divide-border-subtle">
          <div className="min-w-0 pr-2">
            <dt className="text-xs text-text-muted">CPU usage</dt>
            <dd className="font-mono text-xl font-semibold tracking-tight text-text-primary tabular-nums 2xl:text-2xl">
              {safeCpuValue.toFixed(1)}%
            </dd>
          </div>
          <div className="min-w-0 pl-3">
            <dt className="text-xs text-text-muted">Tickrate</dt>
            <dd className={`mt-0.5 inline-flex min-h-6 max-w-full items-center rounded-full px-2 font-mono text-[11px] font-semibold tabular-nums ${getTpsToneClass(
              counts.onlineCount > 0 ? telemetry.tpsAvg : null,
            )}`}>
              {counts.onlineCount === 0
                ? "Idle"
                : telemetry.tpsAvg === null
                  ? "No data"
                  : `${telemetry.tpsAvg.toFixed(1)} TPS`}
            </dd>
          </div>
        </dl>

        {showHostCpu ? (
          <div
            className="flex h-7 w-full items-center"
            role="img"
            aria-label="Host CPU utilisation"
          >
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-muted">
              <div
                className="h-full bg-accent-primary transition-all duration-300"
                style={{ width: `${Math.min(100, Math.max(0, safeCpuValue))}%` }}
              />
            </div>
          </div>
        ) : (
          <CpuSparkline
            points={telemetry.cpuHistory}
            isCollecting={counts.onlineCount > 0 && telemetry.cpuHistory.length < 2}
          />
        )}

        <div className="flex items-center justify-between gap-2 text-xs">
          <span className="text-text-muted truncate">
            {showHostCpu
              ? "Host CPU · 0 servers active"
              : `Server CPU (${counts.onlineCount} active)`}
          </span>
          <span
            className={`inline-flex items-center gap-1.5 whitespace-nowrap font-medium ${
              hasRunningServers || showHostCpu ? "text-status-success" : "text-text-muted"
            }`}
          >
            <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
            {hasRunningServers || showHostCpu ? "Live" : "Standby"}
          </span>
        </div>
      </section>

      {/* Card 3: Memory & Capacity */}
      <section
        aria-label="Memory and Capacity"
        className="flex flex-col justify-between rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3 min-w-0 overflow-hidden"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs font-semibold text-text-secondary truncate">
            Memory &amp; Capacity
          </span>
          <span className="inline-flex h-6 items-center rounded-full bg-surface-muted px-2 text-[11px] font-mono tabular-nums text-text-secondary whitespace-nowrap shrink-0">
            {showHostRam
              ? `${hostRamUsedPct}% used`
              : hasAllocatableCapacity
                ? telemetry.activeAllocatedMb > 0
                  ? `${allocatedPct}% allocated`
                  : "Idle"
                : telemetry.activeAllocatedMb > 0
                  ? `${formatRamGb(telemetry.activeAllocatedMb)} alloc`
                  : "Idle"}
          </span>
        </div>

        {showHostRam ? (
          <>
            <div className="flex flex-wrap items-baseline gap-x-1.5 text-xl 2xl:text-2xl font-semibold tracking-tight text-text-primary font-mono tabular-nums min-w-0">
              <span>{formatRamGb(telemetry.hostRamUsedMb!)}</span>
              <span className="text-xs sm:text-sm font-normal text-text-muted">
                / {formatRamGb(telemetry.hostTotalRamMb!)}
              </span>
            </div>

            <div className="h-2 w-full overflow-hidden rounded-full bg-surface-muted">
              <div
                className={`h-full transition-all duration-300 ${
                  hostRamUsedPct >= 90
                    ? "bg-status-danger"
                    : hostRamUsedPct >= 75
                      ? "bg-status-warning"
                      : "bg-accent-primary"
                }`}
                style={{ width: `${hostRamUsedPct}%` }}
              />
            </div>

            <div className="flex items-center justify-between gap-2 text-xs">
              <span className="text-text-muted truncate">
                {hasAllocatableCapacity
                  ? `${formatRamGb(telemetry.allocatableRamMb!)} allocatable`
                  : "Host RAM"}
              </span>
              <span className="font-mono font-medium tabular-nums text-text-secondary whitespace-nowrap">
                {telemetry.availableRamMb !== null
                  ? `${formatMemoryMb(telemetry.availableRamMb)} free`
                  : "0 servers active"}
              </span>
            </div>
          </>
        ) : (
          <>
            <div className="flex flex-wrap items-baseline gap-x-1.5 text-xl 2xl:text-2xl font-semibold tracking-tight text-text-primary font-mono tabular-nums min-w-0">
              <span>{formatRamGb(telemetry.activeAllocatedMb)}</span>
              {hasAllocatableCapacity ? (
                <span className="text-xs sm:text-sm font-normal text-text-muted">
                  / {formatRamGb(telemetry.allocatableRamMb!)}
                </span>
              ) : (
                <span className="text-xs sm:text-sm font-normal text-text-muted">allocated</span>
              )}
            </div>

            <div className="h-2 w-full overflow-hidden rounded-full bg-surface-muted">
              <div
                className={`h-full transition-all duration-300 ${
                  allocatedPct >= 85 ? "bg-status-warning" : "bg-accent-primary"
                }`}
                style={{ width: `${allocatedPct}%` }}
              />
            </div>

            <div className="flex items-center justify-between gap-2 text-xs">
              <span className="text-text-muted whitespace-nowrap">
                Live RSS: {formatRamGb(telemetry.liveRssMb)}
              </span>
              <span className="font-mono font-medium tabular-nums text-text-secondary whitespace-nowrap">
                {telemetry.availableRamMb !== null
                  ? `${formatMemoryMb(telemetry.availableRamMb)} free`
                  : "Budget loading"}
              </span>
            </div>
          </>
        )}
      </section>

      {/* Card 4: Backups & Schedules */}
      <section
        aria-label="Backups and Schedules"
        className="flex flex-col justify-between rounded-xl border border-border-subtle bg-surface-card p-4 space-y-3 min-w-0 overflow-hidden"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs font-semibold text-text-secondary truncate">
            Backups &amp; Schedules
          </span>
          <Link
            to="/backups"
            className="inline-flex items-center gap-0.5 text-xs font-medium text-text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus rounded whitespace-nowrap shrink-0"
          >
            <span>Manage</span>
            <Icon name="chevron-right" size={12} />
          </Link>
        </div>

        <div className="flex items-baseline justify-between gap-2">
          <span className="text-xl 2xl:text-2xl font-semibold tracking-tight text-text-primary font-mono tabular-nums whitespace-nowrap shrink-0">
            {formatBytes(telemetry.backupTotalBytes)}
          </span>
          <span className="inline-flex h-6 items-center rounded-full bg-surface-muted px-2 text-[11px] font-mono tabular-nums text-text-secondary whitespace-nowrap shrink-0">
            {telemetry.backupCompletedCount} saved
          </span>
        </div>

        {allBackupsCompleted ? (
          <div className="flex h-2 items-center gap-1.5 text-xs leading-none text-text-muted">
            <span
              className="h-1.5 w-1.5 shrink-0 rounded-full bg-status-success"
              aria-hidden="true"
            />
            <span>All snapshots completed</span>
          </div>
        ) : showBackupRatioBar ? (
          <div
            className="h-2 w-full overflow-hidden rounded-full bg-surface-muted flex"
            role="progressbar"
            aria-label="Backup completion ratio"
            aria-valuemin={0}
            aria-valuemax={telemetry.backupTotalCount}
            aria-valuenow={telemetry.backupCompletedCount}
          >
            {backupSuccessPct > 0 && (
              <div
                className="h-full bg-status-success transition-all duration-300"
                style={{ width: `${backupSuccessPct}%` }}
              />
            )}
            {backupFailedPct > 0 && (
              <div
                className="h-full bg-status-danger transition-all duration-300"
                style={{ width: `${backupFailedPct}%` }}
              />
            )}
          </div>
        ) : (
          <div className="h-2 w-full rounded-full bg-surface-muted" aria-hidden="true" />
        )}

        <div className="flex items-center justify-between gap-2 text-xs">
          <span className="text-text-muted truncate">
            Last: {telemetry.lastBackupRelative}
          </span>
          {telemetry.activeSchedulesCount !== null && (
            <span className="font-medium text-text-secondary whitespace-nowrap">
              {telemetry.activeSchedulesCount > 0
                ? `${telemetry.activeSchedulesCount} scheduled`
                : "No schedules"}
            </span>
          )}
        </div>
      </section>
    </div>
  );
}
