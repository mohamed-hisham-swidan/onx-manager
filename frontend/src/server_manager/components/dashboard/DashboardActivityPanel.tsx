import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { Icon, type IconName } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useActivityStore, type ActivityEvent } from "@/stores/activityStore";
import { useEffectiveConnectionState, useIsChannelDegraded } from "@/stores/wsStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { Modal } from "@/components/ui/Modal";
import { activityLabel, activitySummary } from "@/server_manager/utils/activityLabel";
import { useVisibleRows } from "./useVisibleRows";
import type { OperationStatus, OperationSummary } from "@/operations/types";
import { formatRelativeTime, parseServerDate } from "@/server_manager/utils/format";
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
  href?: string;
}

function eventDestination(serverId: string, eventType: string) {
  const section = /backup/i.test(eventType) ? "backups" : /exposure/i.test(eventType) ? "network" : "activity";
  return `/servers/${serverId}/${section}`;
}

function presentEventType(
  eventType: string,
  serverName?: string,
): { icon: IconName; toneClass: string; message: string } {
  const name = serverName || "Server";
  const lower = eventType.toLowerCase();

  if (lower.includes("exposure")) {
    return { icon: "network", toneClass: "bg-surface-muted text-text-secondary", message: activityLabel(eventType) };
  }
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
  if (lower.includes("backup") && /completed|created|succeeded/.test(lower)) {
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
  if (lower.includes("plugin") && lower.includes("install")) {
    return {
      icon: "plugin",
      toneClass: "bg-status-info-bg text-status-info",
      message: `Plugin installed on ${name}`,
    };
  }
  if (lower === "serverstarted" || lower === "server.started" || lower === "serverstartedevent") {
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
    message: `${activityLabel(eventType)} on ${name}`,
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
  return activityLabel(opType)
    .trim()
    .toLowerCase()
    .replace(/[_.-]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

const SUMMARY_HEX_PLUGIN_RE = /'([0-9a-f]{32})'/i;

function formatActivitySummary(log: ServerActivityLog, fallback: string): string {
  const raw = activitySummary(log.summary?.trim() ?? "", log.event_type);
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
}: DashboardActivityPanelProps) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<ActivityFilter>("all");
  const [historyOpen, setHistoryOpen] = useState(false);
  const { ref, limit } = useVisibleRows(56);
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
        href: ev.server_id && serverNames[ev.server_id] ? eventDestination(ev.server_id, ev.event_type) : undefined,
        category: "event",
        timestampMs: ms,
        icon: pres.icon,
        toneClass: pres.toneClass,
        title: pres.message,
        subtitle: ev.event_type.toLowerCase().includes("exposure") ? resolvedName : undefined,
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
            href: resolvedName ? eventDestination(log.server_id, log.event_type) : undefined,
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

  const feed = (items: UnifiedFeedItem[]) => (
    <ul role="list" className="divide-y divide-border-subtle px-4">
      {items.map((item) => {
        const content = (
          <div className="flex h-[55px] w-full items-center gap-2.5 text-left">
            <div className={`flex size-7 shrink-0 items-center justify-center rounded-lg ${item.toneClass}`}><Icon name={item.icon} size={14} /></div>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-1.5">
                <span className="truncate text-xs font-medium" title={item.title}>{item.title}</span>
                {item.statusBadge && <span className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] ${item.statusBadge.className}`}>{item.statusBadge.label}</span>}
              </div>
              {item.subtitle && <p className="truncate text-[11px] text-text-muted">{item.subtitle}</p>}
            </div>
            <span className="shrink-0 text-[11px] text-text-muted">{item.timestampMs ? formatRelativeTime(item.timestampMs) || "just now" : ""}</span>
          </div>
        );
        return <li key={item.key}>{item.operationId ? (
          <button type="button" className="w-full rounded-lg hover:bg-surface-hover" onClick={() => {
            setHistoryOpen(false);
            void handleOpenOperation(item.operationId!);
          }}>{content}</button>
        ) : item.href ? (
          <Link to={item.href} className="block rounded-lg hover:bg-surface-hover" onClick={() => setHistoryOpen(false)}>
            {content}
          </Link>
        ) : content}</li>;
      })}
    </ul>
  );

  return (
    <section
      aria-label="Activity and Tasks"
      className="flex min-h-0 flex-1 flex-col rounded-xl border border-border-subtle bg-surface-card"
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

      <div ref={ref} className="min-h-0 flex-1">
        {feedItems.length ? feed(feedItems.slice(0, limit)) : (
          <p className="mx-auto max-w-56 py-6 text-center text-xs text-text-muted">No recent activity yet. Server actions, backups, and tasks appear here.</p>
        )}
      </div>
      <div className="flex justify-end gap-4 border-t border-border-subtle px-4 py-3 text-xs text-text-accent">
        {clearedBeforeMs !== null && <button type="button" onClick={resetClearedHistory}>Show History</button>}
        {feedItems.length > 0 && <button type="button" onClick={() => setHistoryOpen(true)}>View history</button>}
      </div>
      <Modal open={historyOpen} title="Activity history" onClose={() => setHistoryOpen(false)}>
        {historyOpen && feed(feedItems)}
      </Modal>
    </section>
  );
}
