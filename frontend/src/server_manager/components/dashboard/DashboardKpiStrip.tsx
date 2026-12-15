import { useId } from "react";
import { Link } from "react-router-dom";
import type { HostResourceBudget } from "@/types";
import { formatBytes } from "@/server_manager/utils/format";
import {
  formatRamGb,
  type HostTelemetryMetrics,
  type ServerStatusCounts,
} from "@/server_manager/utils/telemetryAdapter";
import type { ServerResponse } from "@/server_manager/types";
import type { HealthDashboardResponse } from "@/types";

export interface DashboardKpiStripProps {
  hostBudget?: HostResourceBudget | null;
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

  if (isCollecting) return <span className="text-[11px] text-text-muted">Collecting...</span>;
  if (points.length < 2 || points.every((point) => point === points[0])) return null;

  const stepX = width / (points.length - 1);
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
      className="h-7 w-full text-text-accent overflow-visible"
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
  hostBudget,
  counts,
  totalServers,
  telemetry,
  healthDashboard,
  activeServerIds,
  servers,
}: DashboardKpiStripProps) {
  const { allocatableRamMb, hostCpuPercent, hostRamUsedMb, hostTotalRamMb } = telemetry;
  const total = hostBudget?.disk_total_bytes;
  const free = hostBudget?.disk_free_bytes;
  const diskUsed = hostBudget?.disk_used_bytes ?? (total && free != null ? total - free : null);
  const showDisk = total != null && total > 0 && diskUsed != null && diskUsed >= 0 && diskUsed <= total;
  const hasRunningServers = counts.onlineCount > 0;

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

  const value = "text-xl font-semibold tracking-tight text-text-primary tabular-nums";
  const cell = "relative flex min-w-0 flex-col gap-1.5 px-4 py-3 text-xs text-text-secondary hover:bg-surface-hover";
  const shortcut = "font-medium after:absolute after:inset-0 hover:text-text-accent";
  return (
    <div className={`grid grid-cols-2 gap-px overflow-hidden rounded-xl border border-border-subtle bg-border-subtle sm:grid-cols-2 [&>section]:bg-surface-card ${showDisk ? "max-lg:[&>section:first-child]:col-span-2 lg:grid-cols-[1.25fr_1fr_1.1fr_1fr_1fr]" : "lg:grid-cols-4"}`}>
      <section aria-label="Fleet and Players" className={cell}>
        <h2><Link to="/servers" className={shortcut}>Fleet &amp; Players</Link></h2>
        <div className="flex flex-wrap items-baseline gap-x-3">
          <span className={value}>{counts.onlineCount} / {totalServers}</span>
          <span>{telemetry.onlinePlayers} / {telemetry.maxPlayers} players</span>
        </div>
        <div className="relative mt-auto flex flex-wrap gap-x-2 text-[11px]">
          <Link to="/servers?status=running" className="text-text-accent hover:underline">{counts.onlineCount} Online</Link>
          <Link to="/servers?status=stopped" className="hover:underline">{counts.offlineCount} Offline</Link>
          <Link to="/servers?status=attention" className="hover:underline">{counts.attentionCount} Attention</Link>
          {healthAlertsCount > 0 && <span>{healthAlertsCount} health warn</span>}
        </div>
      </section>
      <section aria-label="CPU & TPS" className={cell}>
        <h2><Link to="/servers?sort=cpu" className={shortcut}>Server CPU</Link></h2>
        <div className="flex items-center gap-3">
          <span className={value}>{hasRunningServers ? `${Math.min(100, Math.max(0, telemetry.cpuPercent)).toFixed(1)}%` : "Idle"}</span>
          <div className="min-w-0 flex-1"><CpuSparkline points={telemetry.cpuHistory} isCollecting={hasRunningServers && telemetry.cpuHistory.length < 2} /></div>
        </div>
        <div className="h-1 overflow-hidden rounded-full bg-surface-active">
          <div className="h-full bg-[var(--meter-cpu)]" style={{ width: `${hasRunningServers ? Math.min(100, Math.max(0, telemetry.cpuPercent)) : 0}%` }} />
        </div>
        <div className="mt-auto flex flex-wrap items-center gap-x-2 text-[11px]">
          <span>Host {hostCpuPercent === null ? "—" : `${hostCpuPercent.toFixed(1)}%`}</span>
          <span className="sr-only">Avg TPS</span>
          <span className={`rounded px-1 ${getTpsToneClass(telemetry.tpsAvg)}`}>{!hasRunningServers ? "Idle" : telemetry.tpsAvg == null ? "No data" : `${telemetry.tpsAvg.toFixed(1)} TPS`}</span>
        </div>
      </section>
      <section aria-label="Memory and Capacity" className={cell}>
        <h2><Link to="/settings?tab=general" className={shortcut}>Host Memory</Link></h2>
        <div>{hostRamUsedMb !== null && hostTotalRamMb !== null ? <><span className={value}>{formatRamGb(hostRamUsedMb)}</span> / {formatRamGb(hostTotalRamMb)}</> : <span className={value}>Unavailable</span>}</div>
        {hostRamUsedMb !== null && hostTotalRamMb !== null && hostTotalRamMb > 0 && (
          <div className="h-1 overflow-hidden rounded-full bg-surface-active">
            <div className="h-full bg-[var(--meter-ram)]" style={{ width: `${Math.min(100, 100 * hostRamUsedMb / hostTotalRamMb)}%` }} />
          </div>
        )}
        <span title={`${formatRamGb(telemetry.activeAllocatedMb)} allocated${allocatableRamMb == null ? "" : ` / ${formatRamGb(allocatableRamMb)} budget`}`}>Servers use {formatRamGb(telemetry.liveRssMb)}</span>
      </section>
      {showDisk && <section aria-label="Host Storage" className={cell}>
        <h2><Link to="/settings?tab=integrations" className={shortcut}>Host Storage</Link></h2>
          <div><span className={value}>{formatBytes(diskUsed)}</span> used · <span>{formatBytes(total - diskUsed)}</span> free</div>
        <div className="flex items-center gap-2">
          <div className="h-1 flex-1 overflow-hidden rounded-full bg-surface-active"><div className="h-full bg-[var(--meter-disk)]" style={{width: `${100 * diskUsed / total}%`}} /></div>
          {formatBytes(total)} total
        </div>
      </section>}
      <section aria-label="Backups and Schedules" className={cell}>
        <h2><Link to="/backups" className={shortcut}>Backups</Link></h2>
        <div className="flex flex-wrap items-baseline gap-x-2"><span className={value}>{formatBytes(telemetry.backupTotalBytes)}</span><span>{telemetry.backupCompletedCount} saved</span></div>
        <div className="mt-auto flex flex-wrap gap-x-2 text-[11px]"><span>Last: {telemetry.lastBackupRelative}</span>
          {telemetry.activeSchedulesCount !== null && <Link to="/backups?tab=schedules" className="relative text-text-accent hover:underline">{telemetry.activeSchedulesCount} scheduled</Link>}
        </div>
      </section>
    </div>
  );
}
