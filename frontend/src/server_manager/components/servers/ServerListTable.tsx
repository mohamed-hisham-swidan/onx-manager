import { Link, useNavigate } from "react-router-dom";
import { notice } from "@/server_manager/utils/notice";
import { Icon } from "@/components/ui/Icon";
import { InlineConfirmButton } from "@/components/ui/InlineConfirmButton";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { ServerIcon } from "@/server_manager/components/ServerIcon";
import { ProvisioningProgress } from "@/server_manager/components/ProvisioningProgress";
import { formatDisplayMotd } from "@/server_manager/utils/motd";
import { formatRamGb } from "@/server_manager/utils/telemetryAdapter";
import { resolveServerMode, serverModeLabel } from "@/server_manager/utils/serverMode";
import type { ServerResponse } from "@/server_manager/types";
import {
  formatMemoryMb,
  formatUptime,
  isRetryableProvisioningFailure,
  resolveJoinAddress,
  type ServerLiveTelemetry,
} from "./serversUtils";

export interface ServerListTableProps {
  servers: ServerResponse[];
  backupLabel: (id: string) => string | undefined;
  canExpose: (id: string) => boolean;
  metricsByServerId: Record<string, ServerLiveTelemetry>;
  deletingIds: Record<string, boolean>;
  deleteTargetId: string | null;
  busyServerIds: Set<string>;
  startCooldowns: Record<string, number>;
  now: number;
  copiedAddressId: string | null;
  canPower: (serverId: string) => boolean;
  canFiles?: (serverId: string) => boolean;
  canDelete: boolean;
  onStart: (server: ServerResponse, e?: React.MouseEvent) => void;
  onStop: (server: ServerResponse, e?: React.MouseEvent) => void;
  onRestart: (server: ServerResponse, e?: React.MouseEvent) => void;
  onDelete: (server: ServerResponse, e?: React.MouseEvent) => void;
  onRetryProvisioning: (server: ServerResponse, e?: React.MouseEvent) => void;
  onCopyAddress: (address: string, serverId: string, e: React.MouseEvent) => void;
}

export function ServerListTable({
  servers,
  backupLabel,
  canExpose,
  metricsByServerId,
  deletingIds,
  deleteTargetId,
  busyServerIds,
  startCooldowns,
  now,
  copiedAddressId,
  canPower,
  canFiles,
  canDelete,
  onStart,
  onStop,
  onRestart,
  onDelete,
  onRetryProvisioning,
  onCopyAddress,
}: ServerListTableProps) {
  const navigate = useNavigate();

  return (
    <div className="overflow-x-auto rounded-2xl border border-border-subtle bg-surface-card shadow-2xs">
      <table className="w-full text-sm text-text-primary border-collapse max-md:block">
        <thead className="max-md:sr-only">
          <tr className="border-b border-border-subtle bg-surface-muted/40 text-xs font-semibold text-text-secondary">
            <th scope="col" className="px-3 py-3 text-left">Server</th>
            <th scope="col" className="hidden px-3 py-3 text-left md:table-cell">Software</th>
            <th scope="col" className="hidden px-3 py-3 text-left md:table-cell">Join Address</th>
            <th scope="col" className="hidden px-3 py-3 text-left lg:table-cell">Telemetry</th>
            <th scope="col" className="px-3 py-3 text-left">Status</th>
            <th scope="col" className="px-3 py-3 text-right">Actions</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border-subtle max-md:block">
          {servers.map((s) => {
            const isDeleting =
              Boolean(deletingIds[s.server_id]) || deleteTargetId === s.server_id;
            const isBusy = busyServerIds.has(s.server_id);
            const isCooldown =
              startCooldowns[s.server_id] !== undefined && now < startCooldowns[s.server_id];
            const telemetry = metricsByServerId[s.server_id];
            const { address, isPublic } = resolveJoinAddress(s);
            const isCopied = copiedAddressId === s.server_id;
            const cleanMotd = formatDisplayMotd(s.motd);
            const serverMode = resolveServerMode(s.mode);
            const isRunning = s.status === "running";
            const isStarting = s.status === "starting";
            const isStopping = s.status === "stopping";
            const isProvisioning = s.status === "provisioning";
            const canRetry = isRetryableProvisioningFailure(s);
            const ramLimitMb = telemetry?.ramLimitMb ?? s.max_memory_mb ?? null;
            const uptimeText = isRunning ? formatUptime(s.uptime_seconds) : null;
            const allowPower = canPower(s.server_id);

            return (
              <tr
                key={s.server_id}
                onClick={() => {
                  if (isDeleting) return;
                  navigate(`/servers/${s.server_id}/console`);
                }}
                className={`max-md:grid max-md:grid-cols-[minmax(0,1fr)_auto] transition-colors ${
                  isDeleting
                    ? "opacity-60 pointer-events-none"
                    : "hover:bg-surface-hover/50 cursor-pointer"
                }`}
              >
                {/* Server Identity (+ mobile metadata fallback) */}
                <td className="px-3 py-3">
                  <div className="flex items-center gap-3 min-w-0">
                    <ServerIcon
                      serverId={s.server_id}
                      serverName={s.name}
                      serverType={s.server_type}
                      status={s.status}
                      iconDataUrl={s.icon_data_url}
                      size={40}
                    />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <Link
                          to={`/servers/${s.server_id}/console`}
                          title={s.name}
                          onClick={(e) => {
                            e.stopPropagation();
                            if (isDeleting) e.preventDefault();
                          }}
                          className="break-words font-semibold text-text-primary hover:text-text-accent hover:underline"
                        >
                          {s.name}
                        </Link>
                        {s.active_branch && (
                          <span className="max-w-24 truncate rounded bg-accent-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-text-accent">
                            {s.active_branch}
                          </span>
                        )}
                      </div>
                      {cleanMotd && (
                        <p className="mt-0.5 max-w-[260px] truncate text-xs text-text-muted">
                          {cleanMotd}
                        </p>
                      )}
                      {backupLabel(s.server_id) && (
                        <Link to={`/servers/${s.server_id}/backups`} onClick={(event) => event.stopPropagation()}
                          className="block text-[11px] text-text-muted hover:text-text-accent hover:underline">
                          {backupLabel(s.server_id)}
                        </Link>
                      )}
                      {isRunning && <p className="mt-1 text-[11px] text-text-secondary lg:hidden">
                        {telemetry?.players ?? "—"} players · {telemetry?.tps?.toFixed(1) ?? "—"} TPS · {formatMemoryMb(telemetry?.ramUsedMb)} RAM · {telemetry?.cpuPercent?.toFixed(1) ?? "—"}% CPU
                      </p>}
                      {/* Mobile-only summary so loader, version, and address remain visible */}
                      <div className="mt-1 flex flex-wrap items-center gap-1.5 md:hidden">
                        <LoaderBadge loader={s.server_type} />
                        <span className="text-[11px] text-text-muted">{serverModeLabel(serverMode)}</span>
                        <span className="font-mono text-[11px] text-text-secondary">
                          {s.minecraft_version}
                        </span>
                        <button
                          type="button"
                          onClick={(e) => onCopyAddress(address, s.server_id, e)}
                          aria-label={`Copy join address ${address}`}
                          className="inline-flex max-w-full items-center gap-1 rounded border border-border-subtle bg-surface-muted px-1.5 py-0.5 font-mono text-[11px] text-text-primary"
                        >
                          <span className="truncate">{address}</span>
                        </button>
                      </div>
                    </div>
                  </div>
                </td>

                {/* Software / Version / Mode */}
                <td className="hidden px-3 py-3 text-text-secondary md:table-cell">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <LoaderBadge loader={s.server_type} />
                    <span className="font-mono text-xs">{s.minecraft_version}</span>
                    <span className="rounded border border-border-subtle bg-surface-elevated px-1.5 py-0.5 text-[10px] text-text-muted">
                      {serverModeLabel(serverMode)}
                    </span>
                  </div>
                </td>

                {/* Copyable Join Address */}
                <td className="hidden px-3 py-3 md:table-cell" onClick={(e) => e.stopPropagation()}>
                  <button
                    type="button"
                    onClick={(e) => onCopyAddress(address, s.server_id, e)}
                    aria-label={`Copy join address ${address}`}
                    title={`Copy join address: ${address}`}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-muted/70 px-2 py-1 font-mono text-xs text-text-primary transition-colors hover:border-border-default hover:bg-surface-hover cursor-pointer"
                  >
                    {isPublic && <Icon name="globe" size={12} className="text-status-success" />}
                    <span className="max-w-[180px] truncate">{address}</span>
                    <Icon
                      name={isCopied ? "check" : "copy"}
                      size={12}
                      className={isCopied ? "text-status-success" : "text-text-muted"}
                    />
                  </button>
                </td>

                {/* Live Telemetry or Static Specs */}
                <td className="hidden px-3 py-3 lg:table-cell">
                  {isRunning ? (
                    <div className="space-y-1 whitespace-nowrap text-xs tabular-nums">
                      <div className="flex items-center gap-2.5 text-text-primary">
                        <span>
                          {telemetry?.players ?? "—"}/{s.max_players || 20} players
                        </span>
                        <span className="text-text-muted">·</span>
                        <span>
                          {telemetry?.tps != null ? `${telemetry.tps.toFixed(1)} TPS` : "— TPS"}
                        </span>
                      </div>
                      <div className="text-[11px] text-text-muted">
                        RAM {telemetry?.ramUsedMb != null ? formatRamGb(telemetry.ramUsedMb) : "—"}
                        {ramLimitMb ? ` / ${formatRamGb(ramLimitMb)}` : ""}
                      </div>
                      <div className="flex items-center gap-2 text-[11px] text-text-muted">
                        <span>
                          CPU {telemetry?.cpuPercent != null ? `${telemetry.cpuPercent.toFixed(1)}%` : "—"}
                        </span>
                        {uptimeText && (
                          <>
                            <span>·</span>
                            <span>{uptimeText}</span>
                          </>
                        )}
                      </div>
                    </div>
                  ) : (
                    <div className="space-y-1 whitespace-nowrap text-xs text-text-muted capitalize">
                      <div>{s.gamemode || "survival"} · {s.max_players || 20} slots</div>
                      <div>RAM {ramLimitMb ? formatMemoryMb(ramLimitMb) : "Auto"}</div>
                    </div>
                  )}
                </td>

                {/* Status / Provisioning */}
                <td className="px-3 py-3">
                  <div className="flex flex-col items-start gap-1">
                    <StatusBadge status={s.status} />
                    {isProvisioning && (
                      <ProvisioningProgress
                        serverId={s.server_id}
                        compact
                        initialSnapshot={s.provisioning_progress ?? null}
                        className="min-w-[140px]"
                      />
                    )}
                    {s.status === "provisioning_failed" && s.provisioning_error && (
                      <span
                        title={notice(s.provisioning_error, "Check the install settings and retry.")}
                        className="max-w-[180px] truncate text-[11px] text-status-danger"
                      >
                        {notice(s.provisioning_error, "Check the install settings and retry.")}
                      </span>
                    )}
                  </div>
                </td>

                {/* Actions */}
                <td className="px-3 py-3 max-md:col-span-2 max-md:pt-0" onClick={(e) => e.stopPropagation()}>
                  <div className="flex flex-wrap items-center justify-end gap-1 md:min-w-36">
                    {allowPower && ["stopped", "created", "crashed"].includes(s.status) && (
                      <button
                        type="button"
                        onClick={(e) => onStart(s, e)}
                        disabled={isBusy || isCooldown}
                        aria-label={`Start ${s.name}`}
                        title="Start"
                        className="inline-flex h-8 items-center gap-1 rounded-lg border border-border-subtle bg-surface-elevated px-3 text-xs font-semibold text-text-primary hover:bg-surface-hover disabled:opacity-50"
                      >
                        <Icon name="play" size={12} />
                        <span>{isBusy || isCooldown ? "Starting..." : "Start"}</span>
                      </button>
                    )}

                    {allowPower && canRetry && (
                      <button
                        type="button"
                        onClick={(e) => onRetryProvisioning(s, e)}
                        disabled={isBusy}
                        aria-label={`Retry Provisioning ${s.name}`}
                        title="Retry Provisioning"
                        className="rounded-lg p-1.5 text-status-warning transition-colors hover:bg-status-warning-bg disabled:opacity-40 disabled:hover:bg-transparent cursor-pointer"
                      >
                        <Icon name="restart" size={16} />
                      </button>
                    )}

                    {allowPower && (isRunning || isStarting) && (
                      <>
                        {isRunning && (
                          <button
                            type="button"
                            onClick={(e) => onRestart(s, e)}
                            disabled={isBusy}
                            aria-label={`Restart ${s.name}`}
                            title="Restart"
                            className="rounded-lg p-1.5 text-status-warning transition-colors hover:bg-status-warning-bg disabled:opacity-40 disabled:hover:bg-transparent cursor-pointer"
                          >
                            <Icon name="restart" size={16} />
                          </button>
                        )}
                        <InlineConfirmButton
                          label="Stop"
                          confirmLabel="Sure?"
                          variant="ghost"
                          size="sm"
                          icon="stop"
                          iconOnly
                          stopPropagation
                          disabled={isBusy}
                          ariaLabel={`Stop ${s.name}`}
                          title="Stop"
                          onConfirm={() => onStop(s)}
                        />
                      </>
                    )}

                    {isStopping && (
                      <span
                        aria-label={`${s.name} is stopping`}
                        className="inline-flex h-7 w-7 items-center justify-center text-text-muted"
                      >
                        <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-border-default border-t-accent-primary" />
                      </span>
                    )}

                    <Link
                      to={`/servers/${s.server_id}/console`}
                      onClick={(e) => {
                        if (isDeleting) e.preventDefault();
                      }}
                      title="Open Console"
                      aria-label={`Open Console ${s.name}`}
                      className="rounded-lg p-1.5 text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary"
                    >
                      <Icon name="console" size={16} />
                    </Link>

                    {(!canFiles || canFiles(s.server_id)) && (
                      <Link
                        to={`/servers/${s.server_id}/files`}
                        onClick={(e) => {
                          if (isDeleting) e.preventDefault();
                        }}
                        title="Browse Files"
                        aria-label={`Browse Files ${s.name}`}
                        className="rounded-lg p-1.5 text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary"
                      >
                        <Icon name="files" size={16} />
                      </Link>
                    )}

                    {canExpose(s.server_id) && <Link to={`/servers/${s.server_id}/network`} title="Exposure" aria-label={`Exposure ${s.name}`}
                      className="rounded-lg p-1.5 text-text-muted hover:bg-surface-hover hover:text-text-primary"><Icon name="network" size={16} /></Link>}
                    <Link
                      to={`/servers/${s.server_id}/backups`}
                      onClick={(e) => {
                        if (isDeleting) e.preventDefault();
                      }}
                      title="View Backups"
                      aria-label={`View Backups ${s.name}`}
                      className="rounded-lg p-1.5 text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary"
                    >
                      <Icon name="backup" size={16} />
                    </Link>

                    <Link
                      to={`/servers/${s.server_id}/settings`}
                      onClick={(e) => {
                        if (isDeleting) e.preventDefault();
                      }}
                      title="Server Settings"
                      aria-label={`Server Settings ${s.name}`}
                      className="rounded-lg p-1.5 text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary"
                    >
                      <Icon name="settings" size={16} />
                    </Link>

                    {canDelete && (
                      <button
                        type="button"
                        onClick={(e) => onDelete(s, e)}
                        disabled={isDeleting}
                        aria-label={`Delete ${s.name}`}
                        title="Delete"
                        className="rounded-lg p-1.5 text-text-muted transition-colors hover:bg-status-danger-bg hover:text-status-danger disabled:opacity-40 disabled:hover:bg-transparent cursor-pointer"
                      >
                        <Icon name="trash" size={16} />
                      </button>
                    )}
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
