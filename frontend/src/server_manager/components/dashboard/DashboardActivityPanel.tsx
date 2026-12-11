import { useMemo, useState } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { Icon, type IconName } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useActivityStore, type ActivityEvent } from "@/stores/activityStore";
import { useEffectiveConnectionState, useIsChannelDegraded } from "@/stores/wsStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { toast } from "@/stores/toastStore";
import type { OperationStatus, OperationSummary } from "@/operations/types";
import { formatBytes, formatRelativeTime, parseServerDate } from "@/server_manager/utils/format";
import type { ServerActivityLog, ServerResponse } from "@/server_manager/types";
import type { HostResourceBudget } from "@/types";

export interface DashboardActivityPanelProps {
  servers: ServerResponse[];
  serverNames: Record<string, string>;
  hostBudget?: HostResourceBudget | null;
}

type ActivityFilter = "all" | "tasks" | "events";

interface UnifiedFeedItem {
  key: string;
  category: "task" | "event";
  timestampMs: number;
  icon: IconName;
  toneClass: string;
  title: string;
  subtitle?: string;
  statusBadge?: { label: string; className: string };
  operationId?: string;
}

function presentEventType(
  eventType: string,
  serverName?: string,
): { icon: IconName; toneClass: string; message: string } {
  const name = serverName || "Server";
  const lower = eventType.toLowerCase();

  if (lower.includes("crashed")) {
    return {
      icon: "alert",
      toneClass: "bg-status-danger-bg text-status-danger",
      message: `${name} crashed unexpectedly`,
    };
  }
  if (lower.includes("backup") && lower.includes("fail")) {
    return {
      icon: "backup",
      toneClass: "bg-status-danger-bg text-status-danger",
      message: `Backup failed on ${name}`,
    };
  }
  if (lower.includes("backup")) {
    return {
      icon: "backup",
      toneClass: "bg-status-success-bg text-status-success",
      message: `Backup completed for ${name}`,
    };
  }
  if (lower.includes("plugin") && (lower.includes("remove") || lower.includes("delete"))) {
    return {
      icon: "plugin",
      toneClass: "bg-status-warning-bg text-status-warning",
      message: `Plugin removed from ${name}`,
    };
  }
  if (lower.includes("plugin")) {
    return {
      icon: "plugin",
      toneClass: "bg-status-info-bg text-status-info",
      message: `Plugin installed on ${name}`,
    };
  }
  if (lower.includes("started")) {
    return {
      icon: "play",
      toneClass: "bg-status-success-bg text-status-success",
      message: `${name} came online`,
    };
  }
  if (lower.includes("starting")) {
    return {
      icon: "restart",
      toneClass: "bg-status-warning-bg text-status-warning",
      message: `${name} is starting`,
    };
  }
  if (lower.includes("stopping")) {
    return {
      icon: "stop",
      toneClass: "bg-status-warning-bg text-status-warning",
      message: `${name} is stopping`,
    };
  }
  if (lower.includes("stopped")) {
    return {
      icon: "stop",
      toneClass: "bg-surface-muted text-text-muted",
      message: `${name} stopped`,
    };
  }
  if (lower.includes("restarted")) {
    return {
      icon: "restart",
      toneClass: "bg-status-warning-bg text-status-warning",
      message: `${name} restarted`,
    };
  }
  if (lower.includes("created")) {
    return {
      icon: "plus",
      toneClass: "bg-status-info-bg text-status-info",
      message: `${name} created`,
    };
  }
  if (lower.includes("deleted")) {
    return {
      icon: "trash",
      toneClass: "bg-status-danger-bg text-status-danger",
      message: `${name} deleted`,
    };
  }
  if (lower.includes("config") || lower.includes("property") || lower.includes("settings")) {
    return {
      icon: "settings",
      toneClass: "bg-status-info-bg text-status-info",
      message: `Updated configuration for ${name}`,
    };
  }
  if (lower.includes("provision")) {
    return {
      icon: "server",
      toneClass: "bg-status-info-bg text-status-info",
      message: `Provisioning updated for ${name}`,
    };
  }
  if (lower.includes("discovered")) {
    return {
      icon: "search",
      toneClass: "bg-status-info-bg text-status-info",
      message: `Discovered ${name}`,
    };
  }
  if (lower.includes("vanished")) {
    return {
      icon: "x",
      toneClass: "bg-surface-muted text-text-muted",
      message: `Lost container link for ${name}`,
    };
  }

  return {
    icon: "activity",
    toneClass: "bg-surface-muted text-text-secondary",
    message: `${eventType.replace(/Event$/i, "")} on ${name}`,
  };
}

const OPERATION_TITLE_MAP: Record<string, string> = {
  MODPACK_INSTALL: "Modpack Install",
  MERGE_BRANCH: "Merge Branch",
  CREATE_BRANCH: "Create Branch",
  START_SERVER: "Start Server",
  STOP_SERVER: "Stop Server",
  RESTART_SERVER: "Restart Server",
  SAFE_UPGRADE: "Safe Upgrade",
  BACKUP_CREATE: "Backup Create",
  BACKUP_RESTORE: "Backup Restore",
  WORLD_IMPORT: "World Import",
  SERVER_CREATE: "Create Server",
};

function formatOperationTitle(opType: string): string {
  const key = opType.trim().toUpperCase().replace(/[\s.-]+/g, "_");
  if (OPERATION_TITLE_MAP[key]) {
    return OPERATION_TITLE_MAP[key];
  }
  return opType
    .trim()
    .toLowerCase()
    .replace(/[_.-]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

const SUMMARY_HEX_PLUGIN_RE = /'([0-9a-f]{32})'/i;

function formatActivitySummary(log: ServerActivityLog, fallback: string): string {
  const raw = log.summary?.trim();
  if (!raw) return fallback;

  if (SUMMARY_HEX_PLUGIN_RE.test(raw) && log.details && typeof log.details === "object") {
    const details = log.details as Record<string, unknown>;
    const rawName =
      typeof details.plugin_name === "string"
        ? details.plugin_name
        : typeof details.name === "string"
          ? details.name
          : typeof details.filename === "string"
            ? details.filename.replace(/\.(jar\.disabled|jar|disabled)$/i, "")
            : typeof details.file_name === "string"
              ? details.file_name.replace(/\.(jar\.disabled|jar|disabled)$/i, "")
              : "";
    if (rawName.trim()) {
      return raw.replace(SUMMARY_HEX_PLUGIN_RE, `'${rawName.trim()}'`);
    }
  }
  return raw;
}

function getOperationBadge(status: OperationStatus): {
  label: string;
  className: string;
  icon: IconName;
  toneClass: string;
} {
  if (status === "RUNNING" || status === "PREPARING" || status === "QUEUED") {
    return {
      label: "Running",
      className: "bg-status-info-bg text-status-info",
      icon: "activity",
      toneClass: "bg-status-info-bg text-status-info",
    };
  }
  if (status === "CANCEL_REQUESTED" || status === "CANCELLED") {
    return {
      label: "Cancelled",
      className: "bg-surface-muted text-text-muted",
      icon: "x",
      toneClass: "bg-surface-muted text-text-muted",
    };
  }
  if (status === "FAILED" || status === "TIMED_OUT") {
    return {
      label: "Failed",
      className: "bg-status-danger-bg text-status-danger",
      icon: "alert",
      toneClass: "bg-status-danger-bg text-status-danger",
    };
  }
  return {
    label: "Done",
    className: "bg-status-success-bg text-status-success",
    icon: "check",
    toneClass: "bg-status-success-bg text-status-success",
  };
}

function toMs(ts: string | number | null | undefined): number {
  return parseServerDate(ts)?.getTime() ?? 0;
}

const EVENT_DEDUPE_WINDOW_MS = 10_000;

const EVENT_TYPE_ALIASES: Record<string, string> = {
  server_exposure_enabled: "exposure_enabled",
  server_exposure_disabled: "exposure_disabled",
  server_exposure_removed: "exposure_removed",
};

function normalizeEventTypeKey(eventType: string): string {
  const canonical = eventType
    .trim()
    .replace(/Event$/i, "")
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .replace(/[.\-\s]+/g, "_")
    .replace(/_+/g, "_")
    .replace(/^_|_$/g, "")
    .toLowerCase();
  return EVENT_TYPE_ALIASES[canonical] ?? canonical;
}

function hasNearbyEvent(
  seenByKey: Map<string, number[]>,
  key: string,
  timestampMs: number,
): boolean {
  const existing = seenByKey.get(key);
  if (!existing) return false;
  return existing.some((ts) => Math.abs(ts - timestampMs) <= EVENT_DEDUPE_WINDOW_MS);
}

function recordSeenEvent(
  seenByKey: Map<string, number[]>,
  key: string,
  timestampMs: number,
): void {
  const existing = seenByKey.get(key);
  if (existing) {
    existing.push(timestampMs);
  } else {
    seenByKey.set(key, [timestampMs]);
  }
}

export function DashboardActivityPanel({
  servers,
  serverNames,
  hostBudget,
}: DashboardActivityPanelProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<ActivityFilter>("all");
  const [copiedEndpointId, setCopiedEndpointId] = useState<string | null>(null);
  const liveEvents = useActivityStore((s) => s.events);
  const clearedBeforeMs = useActivityStore((s) => s.clearedBeforeMs);
  const dismissBefore = useActivityStore((s) => s.dismissBefore);
  const resetClearedHistory = useActivityStore((s) => s.resetClearedHistory);
  const connectionState = useEffectiveConnectionState();
  const serverChannelDegraded = useIsChannelDegraded("server:*");

  const canFetchOps = typeof api?.listOperations === "function";
  const operationsQuery = useQuery({
    queryKey: queryKeys.operations.list(15),
    queryFn: () => api.listOperations({ limit: 15 }),
    enabled: canFetchOps,
    staleTime: 15_000,
    retry: false,
  });

  const activityTargetServers = useMemo(() => servers.slice(0, 8), [servers]);
  const canFetchActivity = typeof api?.getServerActivity === "function";
  const activityQueries = useQueries({
    queries: activityTargetServers.map((s) => ({
      queryKey: queryKeys.activity.server(s.server_id),
      queryFn: () => api.getServerActivity(s.server_id, { limit: 5 }),
      enabled: canFetchActivity && Boolean(s.server_id),
      staleTime: 30_000,
      retry: false,
    })),
  });

  const activityQueriesKey = activityQueries
    .map(
      (q, idx) =>
        `${activityTargetServers[idx]?.server_id ?? ""}:${q.dataUpdatedAt}:${Array.isArray(q.data?.items) ? q.data.items.length : 0}`,
    )
    .join("|");

  const allFeedItems = useMemo<UnifiedFeedItem[]>(() => {
    const items: UnifiedFeedItem[] = [];
    const seenEventsByKey = new Map<string, number[]>();

    // 1. Live WebSocket events
    for (const ev of liveEvents as ActivityEvent[]) {
      const resolvedName =
        ev.name ?? (ev.server_id ? serverNames[ev.server_id] : undefined);
      const pres = presentEventType(ev.event_type, resolvedName);
      const ms = toMs(ev.timestamp);
      const dedupeKey = `${ev.server_id ?? ""}:${normalizeEventTypeKey(ev.event_type)}`;
      if (hasNearbyEvent(seenEventsByKey, dedupeKey, ms)) continue;
      recordSeenEvent(seenEventsByKey, dedupeKey, ms);

      items.push({
        key: `ws-${ev.id}`,
        category: "event",
        timestampMs: ms,
        icon: pres.icon,
        toneClass: pres.toneClass,
        title: pres.message,
      });
    }

    // 2. Persisted operations (skip stale operations belonging to deleted servers)
    const ops = Array.isArray(operationsQuery.data)
      ? (operationsQuery.data as OperationSummary[])
      : [];
    for (const op of ops) {
      if (op.target_type === "server" && op.target_id && !serverNames[op.target_id]) {
        continue;
      }
      const ms = toMs(op.started_at || op.created_at);
      if (clearedBeforeMs !== null && ms <= clearedBeforeMs) {
        continue;
      }
      const badge = getOperationBadge(op.status);
      const targetName = op.target_id ? serverNames[op.target_id] : undefined;
      items.push({
        key: `op-${op.id}`,
        category: "task",
        timestampMs: ms,
        icon: badge.icon,
        toneClass: badge.toneClass,
        title: formatOperationTitle(op.type),
        subtitle:
          targetName ??
          (op.target_type === "server"
            ? "Deleted Server"
            : op.target_type !== "system"
              ? formatOperationTitle(op.target_type)
              : undefined),
        statusBadge: { label: badge.label, className: badge.className },
        operationId: op.id,
      });
    }

    // 3. Persisted per-server activity
    if (activityQueriesKey) {
      activityTargetServers.forEach((srv) => {
        const cached = queryClient.getQueryData<{ items?: ServerActivityLog[] }>(
          queryKeys.activity.server(srv.server_id),
        );
        const logs = Array.isArray(cached?.items) ? cached.items : [];
        for (const log of logs) {
          const ms = toMs(log.timestamp);
          if (clearedBeforeMs !== null && ms <= clearedBeforeMs) {
            continue;
          }
          const dedupeKey = `${log.server_id}:${normalizeEventTypeKey(log.event_type)}`;
          if (hasNearbyEvent(seenEventsByKey, dedupeKey, ms)) continue;
          recordSeenEvent(seenEventsByKey, dedupeKey, ms);

          const resolvedName = serverNames[log.server_id];
          const pres = presentEventType(log.event_type, resolvedName);
          items.push({
            key: `act-${log.id}`,
            category: "event",
            timestampMs: ms,
            icon: pres.icon,
            toneClass: pres.toneClass,
            title: formatActivitySummary(log, pres.message),
            subtitle: resolvedName,
          });
        }
      });
    }

    items.sort((a, b) => b.timestampMs - a.timestampMs);
    return items;
  }, [
    liveEvents,
    serverNames,
    operationsQuery.data,
    activityTargetServers,
    activityQueriesKey,
    queryClient,
    clearedBeforeMs,
  ]);

  const feedItems = useMemo(() => {
    if (filter === "all") return allFeedItems;
    return allFeedItems.filter((item) =>
      filter === "tasks" ? item.category === "task" : item.category === "event",
    );
  }, [allFeedItems, filter]);

  function handleClear() {
    const maxItemMs = allFeedItems.reduce(
      (max, item) => (item.timestampMs > max ? item.timestampMs : max),
      0,
    );
    dismissBefore(Math.max(Date.now(), maxItemMs));
  }

  async function handleOpenOperation(operationId: string) {
    try {
      if (typeof api?.getOperation === "function") {
        const detail = await api.getOperation(operationId);
        useOperationStore.getState().setOperation(detail);
      }
    } catch {
      // If fetch fails, the details modal checks the cached entry
    }
    useOperationStore.getState().openDetails(operationId);
  }

  const isWsHealthy = connectionState === "connected" && !serverChannelDegraded;
  const dotClass = isWsHealthy
    ? "bg-status-success"
    : connectionState === "reconnecting" || connectionState === "connecting" || serverChannelDegraded
      ? "bg-status-warning"
      : "bg-text-muted";

  const diskTotalBytes =
    typeof hostBudget?.disk_total_bytes === "number" && hostBudget.disk_total_bytes > 0
      ? hostBudget.disk_total_bytes
      : null;
  const diskFreeBytes =
    diskTotalBytes !== null &&
    typeof hostBudget?.disk_free_bytes === "number" &&
    hostBudget.disk_free_bytes >= 0
      ? Math.min(hostBudget.disk_free_bytes, diskTotalBytes)
      : null;
  const diskUsedBytes =
    diskTotalBytes !== null &&
    typeof hostBudget?.disk_used_bytes === "number" &&
    hostBudget.disk_used_bytes >= 0
      ? Math.min(hostBudget.disk_used_bytes, diskTotalBytes)
      : diskTotalBytes !== null && diskFreeBytes !== null
        ? diskTotalBytes - diskFreeBytes
        : null;
  const diskUsedPct =
    diskTotalBytes !== null && diskUsedBytes !== null
      ? Math.min(100, Math.max(0, Math.round((diskUsedBytes / diskTotalBytes) * 100)))
      : null;

  const endpointServers = useMemo(
    () => servers.filter((s) => Boolean(s.public_address?.trim())),
    [servers],
  );

  function endpointDotClass(status: string): string {
    if (status === "running") return "bg-status-success";
    if (
      status === "starting" ||
      status === "provisioning" ||
      status === "stopping" ||
      status === "restoring"
    ) {
      return "bg-status-warning";
    }
    if (
      status === "crashed" ||
      status === "broken" ||
      status === "provisioning_failed"
    ) {
      return "bg-status-danger";
    }
    return "bg-text-muted";
  }

  function handleCopyEndpoint(address: string, serverId: string) {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(address).catch(() => {});
    }
    setCopiedEndpointId(serverId);
    toast("info", "Address copied", `Copied ${address}`);
  }

  return (
    <section
      aria-label="Activity and Tasks"
      className="flex h-full min-h-[280px] max-h-[520px] flex-col overflow-hidden rounded-xl border border-border-subtle bg-surface-card"
    >
      {/* Panel Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-subtle px-4 py-3">
        <div className="flex items-center gap-2 min-w-0">
          <span className="relative flex h-2 w-2 shrink-0" aria-hidden="true">
            {isWsHealthy && (
              <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-status-success opacity-75" />
            )}
            <span className={`relative inline-flex h-2 w-2 rounded-full ${dotClass}`} />
          </span>
          <h2 className="text-sm font-semibold text-text-primary truncate">
            Activity &amp; Tasks
          </h2>
        </div>

        <div className="flex items-center gap-1.5">
          <div
            role="group"
            aria-label="Filter activity"
            className="inline-flex rounded-lg bg-surface-muted p-0.5 text-[11px]"
          >
            {(["all", "tasks", "events"] as const).map((tab) => {
              const active = filter === tab;
              const label = tab === "all" ? "All" : tab === "tasks" ? "Tasks" : "Events";
              return (
                <button
                  key={tab}
                  type="button"
                  onClick={() => setFilter(tab)}
                  aria-pressed={active}
                  className={`rounded-md px-2 py-1 font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus ${
                    active
                      ? "bg-surface-card text-text-primary shadow-2xs"
                      : "text-text-muted hover:text-text-primary"
                  }`}
                >
                  {label}
                </button>
              );
            })}
          </div>

          {(feedItems.length > 0 || liveEvents.length > 0) && (
            <button
              type="button"
              onClick={handleClear}
              className="rounded-md px-2 py-1 text-[11px] font-medium text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus"
            >
              Clear
            </button>
          )}
        </div>
      </div>

      {clearedBeforeMs !== null && (
        <div className="flex items-center justify-between gap-2 border-b border-border-subtle bg-surface-muted/40 px-4 py-2">
          <span className="text-[11px] font-medium text-text-muted">
            Activity cleared earlier
          </span>
          <button
            type="button"
            onClick={resetClearedHistory}
            className="rounded-md px-2 py-1 text-[11px] font-semibold text-text-accent transition-colors hover:bg-surface-hover hover:underline cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus"
          >
            Show History
          </button>
        </div>
      )}

      {/* Feed Content */}
      <div className="flex-1 overflow-y-auto px-4">
        {feedItems.length === 0 ? (
          <div className="flex h-full min-h-[160px] flex-col items-center justify-center py-6 text-center">
            <div className="mb-2 flex h-9 w-9 items-center justify-center rounded-xl bg-surface-muted text-text-muted">
              <Icon name="activity" size={16} />
            </div>
            <p className="text-xs text-text-muted max-w-[230px]">
              No recent activity yet. Server actions, backups, and tasks appear here.
            </p>
          </div>
        ) : (
          <ul role="list" className="divide-y divide-border-subtle/70">
            {feedItems.map((item) => {
              const relTime = item.timestampMs
                ? formatRelativeTime(item.timestampMs) || "just now"
                : "";
              const content = (
                <div className="flex items-center gap-2.5 py-2.5 text-left w-full">
                  <div
                    className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-lg ${item.toneClass}`}
                  >
                    <Icon name={item.icon} size={13} />
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="truncate text-xs font-medium text-text-primary">
                        {item.title}
                      </span>
                      {item.statusBadge && (
                        <span
                          className={`inline-flex shrink-0 items-center rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${item.statusBadge.className}`}
                        >
                          {item.statusBadge.label}
                        </span>
                      )}
                    </div>
                    {item.subtitle && (
                      <p className="truncate text-[11px] text-text-muted">
                        {item.subtitle}
                      </p>
                    )}
                  </div>
                  {relTime && (
                    <span className="shrink-0 text-[11px] font-mono tabular-nums text-text-muted whitespace-nowrap">
                      {relTime}
                    </span>
                  )}
                </div>
              );

              return (
                <li key={item.key}>
                  {item.operationId ? (
                    <button
                      type="button"
                      onClick={() => {
                        void handleOpenOperation(item.operationId!);
                      }}
                      className="w-full rounded-lg transition-colors hover:bg-surface-hover/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus cursor-pointer"
                    >
                      {content}
                    </button>
                  ) : (
                    content
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* Host Storage & Active Endpoints (derived from already-loaded data) */}
      <div className="space-y-3 border-t border-border-subtle bg-surface-muted/40 px-4 py-3">
        {diskTotalBytes !== null && (
          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-text-muted">
                <Icon name="hard-drive" size={12} />
                <span>Host Storage</span>
              </div>
              <span className="font-mono text-[11px] tabular-nums text-text-secondary whitespace-nowrap">
                {diskUsedPct}% used
              </span>
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-muted">
              <div
                className={`h-full transition-all duration-300 ${
                  (diskUsedPct ?? 0) >= 90
                    ? "bg-status-danger"
                    : (diskUsedPct ?? 0) >= 75
                      ? "bg-status-warning"
                      : "bg-accent-primary"
                }`}
                style={{ width: `${diskUsedPct ?? 0}%` }}
              />
            </div>
            <div className="flex items-center justify-between gap-2 text-[11px]">
              <span className="truncate text-text-muted">
                Disk Free: {formatBytes(diskFreeBytes)} free of{" "}
                {formatBytes(diskTotalBytes)}
              </span>
              {hostBudget?.disk_path && (
                <span
                  className="max-w-[45%] truncate font-mono text-text-muted"
                  title={hostBudget.disk_path}
                >
                  {hostBudget.disk_path}
                </span>
              )}
            </div>
          </div>
        )}

        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-text-muted">
            <Icon name="globe" size={12} />
            <span>Active Endpoints</span>
          </div>

          {endpointServers.length === 0 ? (
            <p className="text-[11px] text-text-muted">No public tunnels active</p>
          ) : (
            <ul role="list" className="space-y-1">
              {endpointServers.map((s) => {
                const address = s.public_address!.trim();
                const isCopied = copiedEndpointId === s.server_id;
                return (
                  <li
                    key={s.server_id}
                    className="flex items-center justify-between gap-2"
                  >
                    <div className="flex min-w-0 items-center gap-2">
                      <span
                        className={`h-1.5 w-1.5 shrink-0 rounded-full ${endpointDotClass(s.status)}`}
                        aria-hidden="true"
                      />
                      <span className="truncate text-xs font-medium text-text-primary">
                        {s.name}
                      </span>
                      <span className="truncate font-mono text-[11px] text-text-muted">
                        {address}
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => handleCopyEndpoint(address, s.server_id)}
                      aria-label={`Copy public address ${address}`}
                      title={`Copy public address: ${address}`}
                      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-text-muted transition-colors hover:bg-surface-hover hover:text-text-primary cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus"
                    >
                      <Icon
                        name={isCopied ? "check" : "copy"}
                        size={12}
                        className={isCopied ? "text-status-success" : undefined}
                      />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>
    </section>
  );
}
