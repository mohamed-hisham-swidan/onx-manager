import { useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { useClipboard } from "@/hooks/useClipboard";
import type {
  RuntimeDiagnosticsResponse,
  ServerDetailResponse,
} from "@/server_manager/types";

export interface ServerRuntimeInfoPanelProps {
  server: ServerDetailResponse;
  runtime?: RuntimeDiagnosticsResponse | null;
  isRunning: boolean;
  isBranchView?: boolean;
  gamePort?: number | null;
  rconPort?: number | null;
}

function formatUptime(totalSeconds: number | null | undefined): string {
  if (totalSeconds == null || totalSeconds <= 0) return "0m";
  const days = Math.floor(totalSeconds / 86400);
  const hours = Math.floor((totalSeconds % 86400) / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = Math.floor(totalSeconds % 60);
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m ${seconds}s`;
  return `${seconds}s`;
}

function formatJava(javaVersion: string | null | undefined): string {
  if (!javaVersion) return "—";
  const value = javaVersion.trim();
  if (/^\d+(\.\d+)*$/.test(value)) return `Java ${value} (OpenJDK)`;
  return value;
}

function shortContainerId(containerId: string | null | undefined): string | null {
  if (!containerId) return null;
  return containerId.length > 12 ? containerId.slice(0, 12) : containerId;
}

function Field({
  label,
  children,
  title,
}: {
  label: string;
  children: React.ReactNode;
  title?: string;
}) {
  return (
    <div className="min-w-0">
      <dt className="text-[10px] font-semibold uppercase tracking-wider text-text-muted">
        {label}
      </dt>
      <dd
        className="mt-0.5 truncate font-mono text-xs font-medium text-text-primary"
        title={title}
      >
        {children}
      </dd>
    </div>
  );
}

export function ServerRuntimeInfoPanel({
  server,
  runtime,
  isRunning,
  isBranchView = false,
  gamePort,
  rconPort,
}: ServerRuntimeInfoPanelProps) {
  const { copy } = useClipboard();
  const stoppedLabel = "Not running";

  const pid = isRunning ? (runtime?.pid ?? (isBranchView ? null : server.deployment_pid ?? null)) : null;
  const containerId = shortContainerId(runtime?.container_id);
  const containerLabel = runtime?.container_name
    ? containerId
      ? `${runtime.container_name} (${containerId})`
      : runtime.container_name
    : containerId ?? (runtime?.runtime_handle ?? null);
  const internalIp = isRunning
    ? (runtime?.internal_ip ??
      (!isBranchView && server.deployment_host ? `${server.deployment_host}` : null))
    : null;
  const resolvedGamePort = gamePort ?? runtime?.port ?? (isBranchView ? "—" : server.port);
  const resolvedRconPort = rconPort ?? runtime?.rcon_port ?? null;
  const uptimeSeconds =
    runtime ? runtime.uptime_seconds : isBranchView ? null : server.uptime_seconds ?? null;
  const rootPath = isBranchView ? null : server.root_path ?? null;
  const [hidden, setHidden] = useState(() => {
    try { return localStorage.getItem("onx.hideHostPath") === "true"; }
    catch { return true; }
  });
  function togglePath() {
    setHidden(!hidden);
    try { localStorage.setItem("onx.hideHostPath", String(!hidden)); }
    catch { /* Storage disabled: retain the choice for this view. */ }
  }
  const conflicts = runtime?.owner_conflicts ?? [];

  return (
    <section
      id="server-runtime-info-panel"
      data-testid="server-runtime-info-panel"
      aria-label="Runtime Info"
      className="rounded-xl border border-border-subtle bg-surface-card px-3.5 py-3 shadow-2xs"
    >
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-[11px] font-bold uppercase tracking-wider text-text-secondary">
          Runtime Info
        </h3>
        <span
          data-testid="runtime-info-state"
          className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
            isRunning
              ? "border-status-success-border bg-status-success-bg text-status-success"
              : "border-border-subtle bg-surface-muted text-text-muted"
          }`}
        >
          {isRunning ? runtime?.provider_status ?? runtime?.status ?? "running" : "Stopped"}
        </span>
      </div>

      <dl className="mt-2.5 grid grid-cols-2 gap-x-4 gap-y-2.5 sm:grid-cols-3 lg:grid-cols-4">
        <Field label="PID">
          {isRunning ? (pid != null ? String(pid) : "—") : stoppedLabel}
        </Field>
        <Field label="Container" title={runtime?.container_id ?? undefined}>
          {containerLabel ?? (isRunning ? "—" : stoppedLabel)}
        </Field>
        <Field label="Internal IP">
          {isRunning ? (internalIp ?? "—") : stoppedLabel}
        </Field>
        <Field label="Ports">
          Game {resolvedGamePort}
          {resolvedRconPort != null ? ` · RCON ${resolvedRconPort}` : ""}
        </Field>
        <Field label="Java">
          {isRunning || runtime?.java_version
            ? formatJava(runtime?.java_version)
            : "—"}
        </Field>
        <Field label="Memory Heap">
          {server.min_memory_mb} MB – {server.max_memory_mb} MB
        </Field>
        <Field label="Uptime">
          {isRunning ? formatUptime(uptimeSeconds) : stoppedLabel}
        </Field>
        <Field label="Restarts">
          {runtime?.restart_count ?? 0}
        </Field>
      </dl>

      {rootPath && (
        <div className="mt-2.5 flex min-w-0 items-center gap-1.5 border-t border-border-subtle/70 pt-2.5">
          <span className="shrink-0 text-[10px] font-semibold uppercase tracking-wider text-text-muted">
            Root Path
          </span>
          <span
            className="min-w-0 flex-1 truncate font-mono text-[11px] text-text-secondary"
            title={hidden ? undefined : rootPath}
          >
            {hidden ? "Hidden" : rootPath}
          </span>
          <button type="button" onClick={togglePath}
            className="inline-flex shrink-0 items-center gap-1 text-xs text-text-secondary hover:text-text-primary">
            <Icon name={hidden ? "eye" : "eye-off"} size={13} />
            {hidden ? "Show path" : "Hide path"}
          </button>
          <button
            type="button"
            data-testid="runtime-info-copy-root-path-btn"
            onClick={() => copy(rootPath, "Root path copied to clipboard")}
            aria-label="Copy root path"
            title="Copy root path"
            className="inline-flex shrink-0 items-center gap-1 rounded-md border border-border-subtle bg-surface-muted px-1.5 py-0.5 text-[11px] font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary transition-colors cursor-pointer"
          >
            <Icon name="copy" size={11} />
            <span>Copy</span>
          </button>
        </div>
      )}

      {conflicts.length > 0 && (
        <div
          role="alert"
          className="mt-2.5 flex flex-wrap items-center gap-1.5 rounded-lg border border-status-warning-border bg-status-warning-bg px-2.5 py-1.5 text-[11px] text-status-warning"
        >
          <Icon name="alert" size={12} className="shrink-0" />
          <span>
            {conflicts.length} runtime ownership{" "}
            {conflicts.length === 1 ? "conflict" : "conflicts"}
          </span>
        </div>
      )}
    </section>
  );
}
