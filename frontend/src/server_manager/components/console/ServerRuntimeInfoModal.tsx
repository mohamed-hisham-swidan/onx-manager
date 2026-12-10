import { Link } from "react-router-dom";
import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { Icon } from "@/components/ui/Icon";
import { stripMinecraftFormatting } from "@/server_manager/utils/motd";
import type {
  RuntimeDiagnosticsResponse,
  ServerDetailResponse,
} from "@/server_manager/types";
import type { ServerExposureResponse } from "@/types";

export interface ServerRuntimeInfoModalProps {
  open: boolean;
  onClose: () => void;
  server: ServerDetailResponse;
  runtime?: RuntimeDiagnosticsResponse | null;
  exposure?: ServerExposureResponse | null;
}

function InfoRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-start justify-between gap-4 py-2">
      <dt className="shrink-0 text-xs text-text-muted">{label}</dt>
      <dd className="text-right text-xs font-medium text-text-primary break-all">{children}</dd>
    </div>
  );
}

function InfoSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section>
      <h4 className="mb-1 text-[11px] font-bold uppercase tracking-wider text-text-secondary">
        {title}
      </h4>
      <dl className="divide-y divide-border-subtle/60">{children}</dl>
    </section>
  );
}

function formatUptime(totalSeconds: number | null | undefined): string {
  if (totalSeconds == null || totalSeconds <= 0) return "—";
  const days = Math.floor(totalSeconds / 86400);
  const hours = Math.floor((totalSeconds % 86400) / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
}

export function ServerRuntimeInfoModal({
  open,
  onClose,
  server,
  runtime,
  exposure,
}: ServerRuntimeInfoModalProps) {
  const cleanedMotd = stripMinecraftFormatting(server.motd ?? "") || "—";
  const providerLabel =
    server.provider === "docker"
      ? "Docker Container"
      : server.provider
        ? "Host Process"
        : "Docker Container (Default)";
  const containerStatus = runtime?.provider_status || runtime?.status || "—";

  return (
    <Modal
      open={open}
      onClose={onClose}
      size="md"
      title="Runtime Info"
      description={`${server.name} · ${server.server_type} ${server.minecraft_version}`}
      footer={
        <div className="flex flex-wrap items-center justify-end gap-2">
          <Button type="button" variant="secondary" size="sm" onClick={onClose}>
            Close
          </Button>
        </div>
      }
    >
      <div data-testid="server-runtime-info-modal" className="space-y-4">
        <InfoSection title="Runtime & Process">
          <InfoRow label="Provider">{providerLabel}</InfoRow>
          <InfoRow label="Container Status">
            <span className="font-mono">{containerStatus}</span>
          </InfoRow>
          <InfoRow label="Runtime Handle">
            <span className="font-mono">{runtime?.runtime_handle ?? "—"}</span>
          </InfoRow>
          <InfoRow label={server.provider === "docker" ? "Internal Container IP" : "Host"}>
            <span className="font-mono">
              {server.deployment_host
                ? `${server.deployment_host}:${server.deployment_port ?? server.port}`
                : "—"}
            </span>
          </InfoRow>
          <InfoRow label="Game Port">
            <span className="font-mono">{server.port}</span>
          </InfoRow>
          <InfoRow label="Uptime">
            <span className="font-mono">
              {formatUptime(runtime?.uptime_seconds ?? server.uptime_seconds)}
            </span>
          </InfoRow>
          <InfoRow label="PID">
            <span className="font-mono">{runtime?.pid ?? server.deployment_pid ?? "—"}</span>
          </InfoRow>
          <InfoRow label="Supervised">{runtime?.supervised ? "Yes" : "No"}</InfoRow>
          <InfoRow label="Restart Count">
            <span className="font-mono">{runtime?.restart_count ?? 0}</span>
          </InfoRow>
          {runtime?.startup_duration_seconds != null && (
            <InfoRow label="Last Startup Duration">
              <span className="font-mono">{runtime.startup_duration_seconds.toFixed(1)}s</span>
            </InfoRow>
          )}
          <InfoRow label="Public Exposure">
            {exposure?.desired_state === "ENABLED" && exposure.targets?.[0]?.public_address ? (
              <div className="inline-flex items-center gap-1.5 flex-wrap justify-end">
                <StatusBadge status={exposure.aggregate_status} />
                <span className="font-mono">{exposure.targets[0].public_address}</span>
                <Link
                  to={`/servers/${server.server_id}/network`}
                  onClick={onClose}
                  className="text-accent-primary hover:underline text-xs"
                >
                  Manage
                </Link>
              </div>
            ) : server.public_address ? (
              <span className="font-mono">{server.public_address}</span>
            ) : (
              <div className="inline-flex items-center gap-1.5">
                <span className="text-text-muted">Not Exposed</span>
                <Link
                  to={`/servers/${server.server_id}/network`}
                  onClick={onClose}
                  className="text-accent-primary hover:underline text-xs"
                >
                  Configure
                </Link>
              </div>
            )}
          </InfoRow>
        </InfoSection>

        {runtime?.owner_conflicts && runtime.owner_conflicts.length > 0 && (
          <section className="rounded-xl border border-status-warning-border bg-status-warning-bg p-4 space-y-1.5">
            <h4 className="text-xs font-bold uppercase tracking-wider text-status-warning flex items-center gap-1.5">
              <Icon name="alert" size={14} />
              <span>Runtime Ownership Conflicts ({runtime.owner_conflicts.length})</span>
            </h4>
            <ul className="space-y-1 text-xs text-text-secondary">
              {runtime.owner_conflicts.map((conflict, idx) => (
                <li key={idx} className="font-mono text-[11px]">
                  {String(conflict.reason ?? "conflict")}: {String(conflict.detail ?? "")}
                </li>
              ))}
            </ul>
          </section>
        )}

        {runtime?.validation_chain && runtime.validation_chain.length > 0 && (
          <InfoSection title="Validation Chain">
            <div className="pt-1 space-y-1">
              {runtime.validation_chain.map((step, idx) => (
                <div key={idx} className="font-mono text-[11px] text-text-secondary">
                  {step}
                </div>
              ))}
            </div>
          </InfoSection>
        )}

        <InfoSection title="JVM & Deployment">
          <InfoRow label="Memory Heap">
            <span className="font-mono">
              {server.min_memory_mb} MB – {server.max_memory_mb} MB
            </span>
          </InfoRow>
          {server.cpu_cores != null && server.cpu_cores > 0 && (
            <InfoRow label="CPU Limit">
              <span className="font-mono">{server.cpu_cores} cores</span>
            </InfoRow>
          )}
          <InfoRow label="Java">
            <span className="font-mono text-[11px]">{runtime?.jvm_command || server.java_args || "—"}</span>
          </InfoRow>
          <InfoRow label="Root Path">
            <span className="font-mono">{server.root_path ?? "—"}</span>
          </InfoRow>
          <InfoRow label="Startup Jar">
            <span className="font-mono">{server.startup_jar ?? "—"}</span>
          </InfoRow>
        </InfoSection>

        <InfoSection title="Gameplay Snapshot">
          <InfoRow label="Minecraft Version">
            <span className="font-mono">{server.minecraft_version}</span>
          </InfoRow>
          <InfoRow label="Server Type">{server.server_type}</InfoRow>
          <InfoRow label="Gamemode">
            <span className="capitalize">{server.gamemode}</span>
          </InfoRow>
          <InfoRow label="Difficulty">
            <span className="capitalize">{server.difficulty}</span>
          </InfoRow>
          <InfoRow label="Max Players">
            <span className="font-mono">{server.max_players}</span>
          </InfoRow>
          <InfoRow label="View / Sim Distance">
            <span className="font-mono">
              {server.view_distance} / {server.simulation_distance} chunks
            </span>
          </InfoRow>
          <InfoRow label="PvP / Whitelist / Online">
            <span>
              {server.pvp ? "PvP" : "No PvP"} ·{" "}
              {server.whitelist ? "Whitelisted" : "Open"} ·{" "}
              {server.online_mode ? "Online" : "Offline"}
            </span>
          </InfoRow>
          <InfoRow label="MOTD">{cleanedMotd}</InfoRow>
        </InfoSection>

        <div className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t border-border-subtle">
          <Link
            to={`/servers/${server.server_id}/files?tab=logs`}
            onClick={onClose}
            data-testid="diagnostics-open-logs-link"
            className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 text-xs font-medium text-text-primary hover:bg-surface-hover transition-colors"
          >
            <Icon name="file" size={13} />
            <span>Logs &amp; Crashes</span>
          </Link>
          <Link
            to={`/servers/${server.server_id}/network`}
            onClick={onClose}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 text-xs font-medium text-text-primary hover:bg-surface-hover transition-colors"
          >
            <Icon name="globe" size={13} />
            <span>Network & Exposure</span>
          </Link>
          <Link
            to={`/servers/${server.server_id}/settings`}
            onClick={onClose}
            className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover transition-colors"
          >
            <Icon name="settings" size={13} />
            <span>Edit in Server Settings</span>
          </Link>
        </div>
      </div>
    </Modal>
  );
}
