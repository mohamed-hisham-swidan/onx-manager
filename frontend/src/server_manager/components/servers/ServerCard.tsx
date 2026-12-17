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

export interface ServerCardProps {
  server: ServerResponse;
  telemetry?: ServerLiveTelemetry;
  backupLabel?: string;
  canExpose?: boolean;
  isDeleting: boolean;
  isBusy: boolean;
  isStartCooldown: boolean;
  copiedAddressId: string | null;
  canPower: boolean;
  canFiles?: boolean;
  canDelete?: boolean;
  onStart: (server: ServerResponse, e?: React.MouseEvent) => void;
  onStop: (server: ServerResponse, e?: React.MouseEvent) => void;
  onRestart: (server: ServerResponse, e?: React.MouseEvent) => void;
  onDelete?: (server: ServerResponse, e?: React.MouseEvent) => void;
  onRetryProvisioning: (server: ServerResponse, e?: React.MouseEvent) => void;
  onCopyAddress: (address: string, serverId: string, e: React.MouseEvent) => void;
}

function tpsColorClass(tps: number | null): string {
  if (tps == null) return "text-text-muted";
  if (tps >= 18) return "text-status-success";
  if (tps >= 15) return "text-status-warning";
  return "text-status-danger";
}

export function ServerCard({
  server: s,
  telemetry,
  backupLabel,
  canExpose,
  isDeleting,
  isBusy,
  isStartCooldown,
  copiedAddressId,
  canPower,
  canFiles = true,
  canDelete = false,
  onStart,
  onStop,
  onRestart,
  onDelete,
  onRetryProvisioning,
  onCopyAddress,
}: ServerCardProps) {
  const navigate = useNavigate();
  const isRunning = s.status === "running";
  const isStarting = s.status === "starting";
  const isStopping = s.status === "stopping";
  const isProvisioning = s.status === "provisioning";
  const isProvisioningFailed = s.status === "provisioning_failed";
  const isBroken = s.status === "broken";
  const showStartButton = ["stopped", "created", "crashed"].includes(s.status);
  const canRetry =
    isRetryableProvisioningFailure(s) ||
    (isBroken && s.provisioning_retryable !== false);

  const serverMode = resolveServerMode(s.mode);
  const cleanMotd = formatDisplayMotd(s.motd);
  const { address, isPublic } = resolveJoinAddress(s);
  const isCopied = copiedAddressId === s.server_id;
  const uptimeText = isRunning ? formatUptime(s.uptime_seconds) : null;

  const ramLimitMb = telemetry?.ramLimitMb ?? s.max_memory_mb ?? null;
  const ramUsedMb = telemetry?.ramUsedMb ?? null;
  const ramPct =
    ramUsedMb != null && ramLimitMb && ramLimitMb > 0
      ? Math.min(100, Math.round((ramUsedMb / ramLimitMb) * 100))
      : 0;

  const cpuPercent = telemetry?.cpuPercent ?? null;
  const cpuBarPct =
    cpuPercent != null ? Math.min(100, Math.max(0, Math.round(cpuPercent))) : 0;

  return (
    <article
      data-testid={`server-card-${s.server_id}`}
      onClick={(event) => {
        if (isDeleting || window.getSelection()?.toString() || (event.target instanceof Element && event.target.closest("button, a, details"))) return;
        navigate(`/servers/${s.server_id}/console`);
      }}
      className={`group relative flex flex-col justify-between min-w-0 rounded-xl border border-border-subtle bg-surface-card p-4 transition-colors duration-150 ${
        isDeleting
          ? "opacity-60 pointer-events-none"
          : "hover:border-border-default cursor-pointer"
      }`}
    >
      <div className="space-y-4">
        {/* Zone 1: Identity Header */}
        <div className="space-y-2.5">
          <div className="flex items-start justify-between gap-3">
            <div className="flex min-w-0 items-center gap-3.5">
              <ServerIcon
                serverId={s.server_id}
                serverName={s.name}
                serverType={s.server_type}
                status={s.status}
                iconDataUrl={s.icon_data_url}
                size={40}
              />
              <div className="min-w-0">
                <Link
                  to={`/servers/${s.server_id}/console`}
                  title={s.name}
                  onClick={(e) => {
                    e.stopPropagation();
                    if (isDeleting) e.preventDefault();
                  }}
                  className="block wrap-anywhere text-base font-semibold text-text-primary transition-colors group-hover:text-text-accent"
                >
                  {s.name}
                </Link>
              </div>
            </div>

              <div className="flex shrink-0 items-center gap-1">
              <StatusBadge
                status={s.status}
                className={isRunning || isStarting ? "animate-none" : ""}
              />
                <details className="relative shrink-0" 
                  onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false; }}
                  onKeyDown={(event) => {
                    if (event.key === "Escape") {
                      event.currentTarget.open = false;
                      event.currentTarget.querySelector("summary")?.focus();
                    }
                  }}>
                  <summary className="cursor-pointer list-none rounded-lg px-2 py-1.5 text-sm font-medium text-text-secondary hover:bg-surface-hover" aria-label={`More actions for ${s.name}`}>More</summary>
                  <div className="absolute right-0 z-20 mt-1 w-44 rounded-lg border border-border-subtle bg-surface-elevated p-1 shadow-lg">
          {canFiles && (
            <Link
              to={`/servers/${s.server_id}/files`}
              onClick={(e) => {
                if (isDeleting) e.preventDefault();
              }}
              title="Browse Files"
              aria-label={`Browse Files ${s.name}`}
              className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-sm text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary"
            >
              <Icon name="files" size={15} /> Files
            </Link>
          )}
          {canExpose && <Link to={`/servers/${s.server_id}/network`} title="Exposure" aria-label={`Exposure ${s.name}`}
            className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-sm text-text-secondary hover:bg-surface-hover hover:text-text-primary"><Icon name="network" size={15} /> Exposure</Link>}
          <Link
            to={`/servers/${s.server_id}/backups`}
            onClick={(e) => {
              if (isDeleting) e.preventDefault();
            }}
            title="View Backups"
            aria-label={`View Backups ${s.name}`}
            className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-sm text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary"
          >
            <Icon name="backup" size={15} /> Backups
          </Link>
          <Link
            to={`/servers/${s.server_id}/settings`}
            onClick={(e) => {
              if (isDeleting) e.preventDefault();
            }}
            title="Server Settings"
            aria-label={`Server Settings ${s.name}`}
            className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-sm text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary"
          >
            <Icon name="settings" size={15} /> Settings
          </Link>
          {canDelete && onDelete && (
            <button
              type="button"
              onClick={(e) => onDelete(s, e)}
              disabled={isDeleting}
              aria-label={`Delete ${s.name}`}
              title="Delete"
              className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-sm text-text-secondary transition-colors border-t border-border-subtle text-status-danger hover:bg-status-danger-bg hover:text-status-danger disabled:opacity-40 disabled:hover:bg-transparent cursor-pointer"
            >
              <Icon name="trash" size={15} /> Delete server
            </button>
          )}
                  </div>
                </details>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <LoaderBadge loader={s.server_type} />
            <span className="whitespace-nowrap  font-mono text-xs text-text-secondary">
              {s.minecraft_version}
            </span>
            <span className="whitespace-nowrap  text-xs font-medium text-text-muted">
              {serverModeLabel(serverMode)}
            </span>
            {s.active_branch && (
              <span className="inline-flex max-w-full items-center gap-1 rounded-md border border-accent-primary/25 bg-accent-primary/10 px-1.5 py-0.5 font-mono text-xs font-medium text-text-accent">
                <Icon name="version-branch" size={11} />
                <span className="truncate">{s.active_branch}</span>
              </span>
            )}
            {uptimeText && (
              <span
                data-testid="server-card-uptime"
                className="ml-auto whitespace-nowrap font-mono text-xs text-text-muted"
              >
                {uptimeText}
              </span>
            )}
          </div>
        </div>

        {/* Zone 2: MOTD & 1-Click Copyable Join Address */}
        <div className="flex flex-wrap items-center gap-2 text-sm text-text-secondary">
          {cleanMotd && (
            <p
              className="min-w-0 basis-full wrap-anywhere text-xs text-text-secondary"
              title={cleanMotd}
            >
              {cleanMotd}
            </p>
          )}
          {isPublic && <Icon name="globe" size={14} />}
          <code className="min-w-0 select-text wrap-anywhere text-text-primary">{address}</code>
          <button type="button" onClick={(e) => onCopyAddress(address, s.server_id, e)}
            aria-label={`Copy join address ${address}`}
            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-text-accent hover:bg-surface-hover">
            <Icon name={isCopied ? "check" : "copy"} size={13} />{isCopied ? "Copied" : "Copy"}
          </button>
        </div>

        {/* Zone 3: Alive Telemetry / Provisioning / Offline Specs */}
        {isRunning ? (
          <div className="space-y-2.5 border-t border-border-subtle pt-3">
            <div className="grid grid-cols-2 gap-3">
              <div>
                <div className="text-xs text-text-muted">Players</div>
                <div className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-text-primary">
                  {telemetry?.players ?? "—"}{" "}
                  <span className="text-xs font-normal text-text-muted">
                    / {s.max_players || 20}
                  </span>
                </div>
              </div>

              <div>
                <div className="text-xs text-text-muted">TPS</div>
                <div
                  className={`mt-0.5 font-mono text-sm font-semibold tabular-nums ${tpsColorClass(
                    telemetry?.tps ?? null,
                  )}`}
                >
                  {telemetry?.tps != null ? telemetry.tps.toFixed(1) : "—"}
                </div>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3 border-t border-border-subtle/70 pt-2.5">
              <div>
                <div className="flex items-center justify-between text-xs">
                  <span className="text-text-muted">Memory</span>
                  <span className="font-mono tabular-nums text-text-secondary">
                    {ramUsedMb != null ? formatRamGb(ramUsedMb) : "—"}
                    {ramLimitMb ? ` / ${formatRamGb(ramLimitMb)}` : ""}
                  </span>
                </div>
                <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-surface-muted">
                  <div
                    className={`h-full transition-all duration-300 ${
                      ramPct >= 85 ? "bg-status-warning" : "bg-accent-primary"
                    }`}
                    style={{ width: `${ramPct}%` }}
                  />
                </div>
              </div>

              <div>
                <div className="flex items-center justify-between text-xs">
                  <span className="text-text-muted">CPU</span>
                  <span className="font-mono tabular-nums text-text-secondary">
                    {cpuPercent != null ? `${cpuPercent.toFixed(1)}%` : "—"}
                  </span>
                </div>
                <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-surface-muted">
                  <div
                    className={`h-full transition-all duration-300 ${
                      cpuBarPct >= 85 ? "bg-status-warning" : "bg-status-success"
                    }`}
                    style={{ width: `${cpuBarPct}%` }}
                  />
                </div>
              </div>
            </div>
          </div>
        ) : isProvisioning ? (
          <div className="rounded-xl border border-border-subtle bg-surface-elevated/70 p-3">
            <ProvisioningProgress
              serverId={s.server_id}
              compact
              initialSnapshot={s.provisioning_progress ?? null}
            />
          </div>
        ) : isProvisioningFailed || isBroken ? (
          <div
            role="status"
            className="flex flex-wrap items-center justify-between gap-2 text-xs"
          >
            <div className="flex items-start gap-2 text-status-danger">
              <Icon name="alert" size={14} className="mt-0.5 shrink-0" />
              <span className="truncate">
                {notice(s.provisioning_error, isBroken ? "Check the server files before starting." : "Check the install settings and retry.")}
              </span>
            </div>
            {(isProvisioningFailed || isBroken) && canRetry && canPower && (
              <button
                type="button"
                onClick={(e) => onRetryProvisioning(s, e)}
                disabled={isBusy}
                aria-label={
                  isBroken
                    ? `Retry ${s.name}`
                    : `Retry Provisioning ${s.name}`
                }
                className="inline-flex w-fit items-center gap-1.5 rounded-lg border border-status-warning-border bg-surface-card px-2.5 py-1 text-xs font-semibold text-status-warning transition-colors hover:bg-status-warning-bg disabled:opacity-40 cursor-pointer"
              >
                <Icon name="restart" size={12} />
                <span>{isBroken ? "Retry" : "Retry Provisioning"}</span>
              </button>
            )}
          </div>
        ) : (
          <div className="grid grid-cols-2 gap-3 border-t border-border-subtle pt-3">
            <div className="min-w-0">
              <div className="text-xs font-medium text-text-muted">
                Gamemode
              </div>
              <div className="mt-0.5 truncate font-mono text-sm font-semibold capitalize text-text-primary">
                {s.gamemode || "survival"}
              </div>
            </div>
            <div className="min-w-0">
              <div className="text-xs font-medium text-text-muted">
                Max Players
              </div>
              <div className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-text-primary">
                {s.max_players || 20}
              </div>
            </div>
            <div className="col-span-2 grid grid-cols-2 gap-x-6 gap-y-2 border-t border-border-subtle pt-3 text-xs text-text-muted">
              <div className="flex justify-between gap-2">
                Memory <span className="font-mono text-text-secondary">{ramLimitMb ? formatMemoryMb(ramLimitMb) : "Auto"}</span>
              </div>
              <div className="flex justify-between gap-2">
                CPU <span className="font-mono text-text-secondary">{s.cpu_cores ? `${s.cpu_cores} cores` : "Auto"}</span>
              </div>
            </div>
          </div>
        )}
      </div>

      {backupLabel && (
        <Link to={`/servers/${s.server_id}/backups`} onClick={(event) => event.stopPropagation()}
          className="mt-auto flex min-h-8 items-end pt-2 text-xs text-text-muted hover:text-text-accent hover:underline">
          {backupLabel}
        </Link>
      )}
      <div
        className="mt-3 flex flex-wrap items-center justify-between gap-y-2 border-t border-border-subtle/70 pt-3"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-1">
          <Link
            to={`/servers/${s.server_id}/console`}
            onClick={(e) => {
              if (isDeleting) e.preventDefault();
            }}
            title="Open Console"
            aria-label={`Open Console ${s.name}`}
              className="inline-flex items-center gap-2 rounded-lg px-2 py-1.5 text-sm font-medium text-text-accent hover:bg-surface-hover"
          >
            <Icon name="console" size={15} />
              {s.status === "crashed" ? "View crash logs" : "Console"}
          </Link>
        </div>

        <div className="flex items-center gap-1">
          {canPower && showStartButton && (
            <button
              type="button"
              onClick={(e) => onStart(s, e)}
              disabled={isBusy || isStartCooldown}
              aria-label={`Start ${s.name}`}
              title="Start"
              className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-transparent bg-accent-primary px-3 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50"
            >
              <Icon name="play" size={12} />
              <span>{isBusy || isStartCooldown ? "Starting..." : "Start"}</span>
            </button>
          )}

          {canPower && (isRunning || isStarting) && (
            <>
              {isRunning && (
                <button
                  type="button"
                  onClick={(e) => onRestart(s, e)}
                  disabled={isBusy}
                  aria-label={`Restart ${s.name}`}
                  title="Restart"
                  className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-border-subtle px-2.5 text-xs font-medium text-text-primary hover:bg-surface-hover disabled:opacity-40"
                >
                  <Icon name="restart" size={13} />
                  Restart
                </button>
              )}
              <InlineConfirmButton
                label="Stop"
                confirmLabel="Sure?"
                variant="secondary"
                size="sm"
                icon="stop"
                className="h-8"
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
              className="inline-flex items-center gap-1.5 px-2 py-1 text-xs text-text-muted"
            >
              <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-border-default border-t-accent-primary" />
              <span>Stopping...</span>
            </span>
          )}
        </div>
      </div>
    </article>
  );
}
