import { useMemo } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { formatBytes, formatDateTime, formatRelativeTime, parseServerDate } from "@/server_manager/utils/format";
import { resolveBackupServer } from "./backupUtils";
import type { BackupResponse } from "@/types";

export interface BackupStatsStripProps {
  backups: BackupResponse[];
  serverMap: Map<string, string>;
  serversResolved: boolean;
  activeSchedulesCount?: number;
  onSchedules?: () => void;
  onFilterFailed: () => void;
}

const cell = "flex min-w-0 flex-col gap-1.5 bg-surface-card px-4 py-3 text-xs text-text-secondary";
const value = "text-xl font-semibold tracking-tight text-text-primary tabular-nums";

export function BackupStatsStrip({
  backups, serverMap, serversResolved, activeSchedulesCount, onSchedules, onFilterFailed,
}: BackupStatsStripProps) {
  const { canAccessGlobalSettings } = useAuthPermissions();
  const cache = useQuery({
    queryKey: queryKeys.p55.cacheUsage(),
    queryFn: () => createAuthenticatedApi().getCacheUsage(),
    enabled: canAccessGlobalSettings,
    staleTime: 45_000,
  });
  const { archives, totalBytes, latest, latestTime, failed, running, pinned } = useMemo(() => {
    let archives = 0, totalBytes = 0, failed = 0, running = 0, pinned = 0;
    let latest: BackupResponse | undefined;
    let latestTime = 0;
    for (const backup of backups) {
      if (backup.tier === "tier_2") archives++;
      totalBytes += backup.size_bytes || 0;
      if (backup.pinned) pinned++;
      if (backup.status === "failed" || backup.status === "failed_timeout") failed++;
      if (["in_progress", "running", "pending"].includes(backup.status)) running++;
      if (backup.status === "completed") {
        const time = parseServerDate(backup.completed_at ?? backup.created_at)?.getTime();
        if (time && time > latestTime) {
          latest = backup;
          latestTime = time;
        }
      }
    }
    return { archives, totalBytes, latest, latestTime, failed, running, pinned };
  }, [backups]);
  const lastServer = latest && resolveBackupServer(latest, serverMap, serversResolved);
  const snapshots = backups.length - archives;

  return (
    <div className="grid grid-cols-2 gap-px overflow-hidden rounded-xl border border-border-subtle bg-border-subtle lg:grid-cols-5">
      <section className={cell}>
        <h2>Total Backups</h2>
        <span className={value}>{backups.length}</span>
        <span>{snapshots} {snapshots === 1 ? "snapshot" : "snapshots"} · {archives} {archives === 1 ? "archive" : "archives"}</span>
      </section>
      <section className={cell}>
        <h2>Backup storage</h2>
        <span className={value}>{formatBytes(totalBytes)}</span>
        {canAccessGlobalSettings && (
          <div className="flex flex-wrap gap-x-1">
            <Link to="/settings?tab=integrations" className="text-text-accent hover:underline">Shared loader &amp; modpack cache</Link>
            {cache.data ? formatBytes(cache.data.loader_bytes + cache.data.modpack_bytes) : cache.isError ? "Unavailable" : "Loading…"}
          </div>
        )}
      </section>
      <section className={cell}>
        <h2>Last completed job</h2>
        {latest && lastServer ? (
          <>
            <span className={value} title={formatDateTime(latestTime)}>{formatRelativeTime(latestTime)}</span>
            {lastServer.deleted ? lastServer.name : (
              <Link className="truncate text-text-accent hover:underline" title={lastServer.name} to={`/servers/${latest.server_id}/backups`}>{lastServer.name}</Link>
            )}
          </>
        ) : <span>No completed backups</span>}
      </section>
      <section className={cell}>
        <h2>Active schedules</h2>
        <span className={value}>{activeSchedulesCount ?? "—"}</span>
        {onSchedules ? (
          <button type="button" className="w-fit text-text-accent hover:underline" onClick={onSchedules}>View schedules</button>
        ) : <span>Automatic backups</span>}
      </section>
      <section className={`${cell} col-span-2 lg:col-span-1`}>
        <h2>Backup jobs</h2>
        {failed > 0 ? (
          <button type="button" className="w-fit text-lg font-semibold text-status-danger hover:underline" onClick={onFilterFailed}>{failed} Failed</button>
        ) : running > 0 ? (
          <span className="text-lg font-semibold text-status-info">{running} Running</span>
        ) : backups.length ? (
          <span className="text-lg font-semibold text-text-primary">No failed jobs</span>
        ) : <span className={value}>—</span>}
        <span>{pinned} pinned</span>
        <span>Job status does not verify files or guarantee recovery.</span>
      </section>
    </div>
  );
}
