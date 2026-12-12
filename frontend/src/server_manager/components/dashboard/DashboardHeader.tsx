import { Link } from "react-router-dom";
import { isDatabaseReady } from "@/server_manager/utils/telemetryAdapter";
import { formatUptime } from "@/server_manager/components/servers/serversUtils";
import {
  isAttentionStatus,
  isServerAttentionAcknowledged,
  useAttentionAckStore,
} from "@/stores/attentionAckStore";
import type { ServerResponse } from "@/server_manager/types";
import type { HealthDashboardResponse, HealthResponse } from "@/types";

export interface DashboardHeaderProps {
  health?: HealthResponse | null;
  setupVersion?: string | null;
  healthDashboard?: HealthDashboardResponse | null;
  servers: ServerResponse[];
  permissions: {
    canCreate: boolean;
    canImport: boolean;
  };
}


export function DashboardHeader({
  health,
  setupVersion,
  healthDashboard,
  servers,
  permissions,
}: DashboardHeaderProps) {
  const versionRaw = health?.version || setupVersion || null;
  const versionLabel = versionRaw
    ? versionRaw.startsWith("v")
      ? versionRaw
      : `v${versionRaw}`
    : null;
  const panelUptime = formatUptime(health?.uptime_seconds);
  const dockerKnown = typeof health?.docker === "boolean";
  const dockerConnected = health?.docker === true;
  const dbKnown = typeof health?.database === "string" && health.database.trim().length > 0;
  const dbReady = isDatabaseReady(health?.database);

  const acknowledgedByServerId = useAttentionAckStore((s) => s.acknowledgedByServerId);
  const rawAttentionServers = servers.filter((s) => isAttentionStatus(s.status));
  const attentionServers = rawAttentionServers.filter(
    (s) => !isServerAttentionAcknowledged(s, acknowledgedByServerId[s.server_id]),
  );
  const serverById = new Map(servers.map((s) => [s.server_id, s]));
  const criticalEntries =
    healthDashboard?.servers && healthDashboard.servers.length > 0
      ? healthDashboard.servers.filter((entry) => {
          const srv = serverById.get(entry.server_id);
          if (!srv || entry.status !== "critical") return false;
          if (srv.status === "stopped" || srv.status === "created" || srv.status === "stopping") {
            return false;
          }
          return !isServerAttentionAcknowledged(srv, acknowledgedByServerId[entry.server_id]);
        })
      : [];
  const criticalCount =
    healthDashboard?.servers && healthDashboard.servers.length > 0
      ? criticalEntries.length
      : (healthDashboard?.critical ?? 0);
  const showAttentionBanner =
    health?.docker === false || attentionServers.length > 0 || criticalCount > 0;

  const singleTargetServerId =
    attentionServers.length === 1
      ? attentionServers[0].server_id
      : attentionServers.length === 0 && criticalEntries.length === 1
        ? criticalEntries[0].server_id
        : null;

  const targetHref = singleTargetServerId
    ? `/servers/${singleTargetServerId}/console`
    : "/servers?status=attention";

  return (
    <header className="flex flex-wrap items-center gap-x-5 gap-y-2 text-xs text-text-secondary">
      <h1 className="text-2xl font-semibold tracking-tight text-text-primary">Dashboard</h1>
      <div role="status" aria-label="Daemon status" className="order-last flex flex-wrap items-center gap-3 sm:order-none">
        {dockerKnown && <span className="flex items-center gap-1.5">
          <span className={`size-2 rounded-full ${dockerConnected ? "bg-status-success" : "bg-status-danger"}`} />
          {dockerConnected ? "Docker Connected" : "Docker Offline"}
        </span>}
        {dbKnown && <span className="flex items-center gap-1.5">
          <span className={`size-2 rounded-full ${dbReady ? "bg-status-success" : "bg-status-warning"}`} />
          {dbReady ? "Database Ready" : "Database Degraded"}
        </span>}
        {versionLabel && <Link to="/info" className="text-text-muted hover:text-text-accent">{versionLabel}</Link>}
        {panelUptime && <Link to="/info" className="text-text-muted hover:text-text-accent">Panel {panelUptime}</Link>}
      </div>
      <div className="ml-auto flex items-center gap-4 font-medium">
        {permissions.canImport && <Link to="/servers/import" className="hover:underline">Import</Link>}
        {permissions.canCreate && servers.length > 0 && <Link to="/servers/create" className="rounded-lg bg-accent-primary px-3 py-2 text-accent-contrast-text hover:bg-accent-hover">New Server</Link>}
      </div>
      {showAttentionBanner && <div role="alert" className="flex min-w-0 basis-full items-center gap-3">
        <span className="truncate">{health?.docker === false ? "Docker engine is offline. Start Docker to resume."
          : attentionServers.length === 1 ? `${attentionServers[0].name} needs attention (${attentionServers[0].status.replace(/_/g, " ")}).`
          : `${attentionServers.length || criticalCount} servers need attention.`}</span>
        {(attentionServers.length > 0 || criticalCount > 0) && <Link className="shrink-0 text-text-accent hover:underline" to={targetHref}>
          {singleTargetServerId ? "Open Console" : "Inspect Servers"}
        </Link>}
      </div>}
    </header>
  );
}
