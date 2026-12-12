import { useMemo, useState } from "react";
import { notice } from "@/server_manager/utils/notice";
import { useVisibleRows } from "./useVisibleRows";
import { Link } from "react-router-dom";
import { Icon } from "@/components/ui/Icon";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { ServerIcon } from "@/server_manager/components/ServerIcon";
import {
  formatMemoryMb,
  isRetryableProvisioningFailure,
  resolveJoinAddress,
  type ServerLiveTelemetry,
} from "@/server_manager/components/servers/serversUtils";
import { formatRamGb } from "@/server_manager/utils/telemetryAdapter";
import type { ServerResponse } from "@/server_manager/types";
import type { HostResourceBudget } from "@/types";

export interface DashboardFleetPanelProps {
  children?: React.ReactNode;
  servers: ServerResponse[];
  onRefresh: () => void;
  metricsByServerId: Record<string, ServerLiveTelemetry>;
  hostBudget?: HostResourceBudget | null;
  busyServerIds: Set<string>;
  startCooldowns: Record<string, number>;
  nowMs: number;
  copiedAddressId: string | null;
  canPower: (serverId: string) => boolean;
  onStart: (server: ServerResponse, e?: React.MouseEvent) => void;
  onStartAll: (targets: ServerResponse[]) => void;
  onStop: (server: ServerResponse, e?: React.MouseEvent) => void;
  onRestart: (server: ServerResponse, e?: React.MouseEvent) => void;
  onRetryProvisioning: (server: ServerResponse, e?: React.MouseEvent) => void;
  onCopyAddress: (address: string, serverId: string, e: React.MouseEvent) => void;
}

function isStartable(server: ServerResponse): boolean {
  return (
    server.status === "stopped" ||
    server.status === "created" ||
    server.status === "crashed"
  );
}

export function DashboardFleetPanel({
  children,
  servers,
  onRefresh,
  metricsByServerId,
  hostBudget,
  busyServerIds,
  startCooldowns,
  nowMs,
  copiedAddressId,
  canPower,
  onStart,
  onStartAll,
  onStop,
  onRestart,
  onRetryProvisioning,
  onCopyAddress,
}: DashboardFleetPanelProps) {
  const { ref, limit } = useVisibleRows(68);
  const [confirmStartAllOpen, setConfirmStartAllOpen] = useState(false);

  const startableServers = useMemo(
    () => servers.filter((s) => isStartable(s) && canPower(s.server_id)),
    [servers, canPower],
  );

  const estimatedStartAllRamMb = useMemo(
    () =>
      startableServers.reduce(
        (sum, s) => sum + Math.max(0, s.max_memory_mb ?? 2048),
        0,
      ),
    [startableServers],
  );

  const exceedsBudgetForStartAll =
    Boolean(hostBudget) &&
    typeof hostBudget?.available_ram_mb === "number" &&
    estimatedStartAllRamMb > hostBudget.available_ram_mb;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex min-h-[51px] flex-wrap items-center gap-3 rounded-t-xl border border-border-subtle bg-surface-card px-4 py-3 text-xs">
        <h2 className="mr-auto text-sm font-semibold">Fleet Overview</h2>
        {startableServers.length > 1 && <button type="button" className="text-text-secondary hover:underline" onClick={() => setConfirmStartAllOpen(true)}>Start All</button>}
        <Link to="/servers" className="inline-flex items-center gap-1 text-text-accent hover:underline">All Servers <Icon name="chevron-right" size={13} /></Link>
      </div>
      <div ref={ref} className="min-h-0 flex-1">
        <div className="rounded-b-xl border-x border-b border-border-subtle bg-surface-card">
        {servers.slice(0, limit).map((s) => {
          const id = s.server_id;
          const metrics = metricsByServerId[id];
          const { address, isPublic } = resolveJoinAddress(s);
          const running = s.status === "running";
          const busy = busyServerIds.has(id);
          const cooldown = startCooldowns[id] > nowMs;
          const action = "inline-flex h-8 items-center justify-center gap-1 rounded-lg px-2 text-xs font-medium text-text-secondary hover:bg-surface-hover disabled:opacity-50";
          return (
            <article key={id} className="group relative flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border-subtle px-3 py-2 last:border-0 hover:bg-surface-hover/50 @lg:h-[68px] @lg:flex-nowrap">
              <ServerIcon serverId={id} serverName={s.name} serverType={s.server_type} status={s.status} iconDataUrl={s.icon_data_url ?? null} size={34} />
              <div className="min-w-0 flex-1 basis-36 @lg:basis-0">
                <div className="flex items-center gap-2">
                  <Link to={`/servers/${id}/console`} className="truncate text-sm font-semibold after:absolute after:inset-0 hover:text-text-accent">{s.name}</Link>
                  <StatusBadge status={s.status} />
                  {s.active_branch && s.active_branch !== "main" && <span className="max-w-24 truncate text-[11px] text-text-muted">{s.active_branch}</span>}
                </div>
                <div className="flex flex-wrap items-center gap-x-2 text-[11px] text-text-muted @lg:flex-nowrap">
                  <span className="shrink-0 capitalize">{s.server_type} {s.minecraft_version}</span>
                  {s.provisioning_error && <span className="truncate">{notice(s.provisioning_error, "Check the install settings.")}</span>}
                  <button type="button" className={`relative truncate hover:underline ${isPublic ? "text-text-accent" : ""}`} title={address} aria-label={`Copy join address ${address}`} onClick={(event) => onCopyAddress(address, id, event)}>
                    {isPublic && <Icon name="globe" size={11} className="mr-1 inline" />}{copiedAddressId === id ? "Copied" : address}
                  </button>
                </div>
              </div>
              {running && <div className="text-right text-xs tabular-nums text-text-secondary">
                <div>{metrics?.tps?.toFixed(1) ?? "—"} TPS</div>
                <div className="text-[11px] text-text-muted">{formatMemoryMb(metrics?.ramUsedMb)} RAM</div>
              </div>}
              <div className="relative ml-auto flex items-center justify-end gap-1 @lg:min-w-32">
                {s.status === "starting" && <button type="button" className={action} onClick={onRefresh}>Check now</button>}
                {canPower(id) && <>
                  {running && <button type="button" className={action} disabled={busy} aria-label="Restart" title="Restart" onClick={(event) => onRestart(s, event)}><Icon name="restart" size={15} /></button>}
                  {(running || s.status === "starting") && <button type="button" className={action} disabled={busy} onClick={() => onStop(s)}><Icon name="stop" size={12} />Stop</button>}
                  {isStartable(s) && <button type="button" className={action} disabled={busy || cooldown} onClick={(event) => onStart(s, event)}><Icon name="play" size={12} />{busy || cooldown ? "Starting..." : "Start"}</button>}
                  {(isRetryableProvisioningFailure(s) || (s.status === "broken" && s.provisioning_retryable !== false)) && <button type="button" className={action} disabled={busy} onClick={(event) => onRetryProvisioning(s, event)}>Retry</button>}
                </>}
                <Link to={`/servers/${id}/console`} aria-label={`Open Console & Terminal for ${s.name}`} title="Console" className={action}><Icon name="console" size={16} /></Link>
              </div>
            </article>
          );
        })}
        </div>
        {servers.length < limit && children}
      </div>
      <ConfirmDialog
        open={confirmStartAllOpen}
        title={`Start ${startableServers.length} servers?`}
        description={
          exceedsBudgetForStartAll && hostBudget
            ? `This will start ${startableServers.length} servers requiring ~${formatRamGb(estimatedStartAllRamMb)} RAM, which exceeds ${formatMemoryMb(hostBudget.available_ram_mb)} currently free host memory.`
            : `This will start ${startableServers.length} stopped servers (${startableServers.map((s) => s.name).slice(0, 3).join(", ")}${startableServers.length > 3 ? ` +${startableServers.length - 3} more` : ""}).`
        }
        confirmLabel="Start All Servers"
        cancelLabel="Cancel"
        variant={exceedsBudgetForStartAll ? "danger" : "info"}
        onConfirm={() => {
          setConfirmStartAllOpen(false);
          onStartAll(startableServers);
        }}
        onCancel={() => setConfirmStartAllOpen(false)}
      />
    </div>
  );
}
