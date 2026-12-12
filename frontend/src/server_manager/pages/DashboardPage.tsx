import { useEffect, useMemo, useRef, useState } from "react";
import { notice } from "@/server_manager/utils/notice";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  useRestartServer,
  useRetryProvisioningServer,
  useServersList,
  useStartServer,
  useStopServer,
} from "@/server_manager/hooks/useServers";
import { useHostResources } from "@/server_manager/hooks/useHostResources";
import { useSchedulesList } from "@/server_manager/hooks/useBackups";
import { isActiveBackupSchedule } from "@/server_manager/components/backups/backupUtils";
import { formatDateTime, formatRelativeTime, parseServerDate } from "@/server_manager/utils/format";
import { useFleetMetrics } from "@/server_manager/components/servers/useFleetMetrics";
import { useFleetPermissions } from "@/server_manager/components/servers/serversUtils";
import { DashboardHeader } from "@/server_manager/components/dashboard/DashboardHeader";
import { DashboardKpiStrip } from "@/server_manager/components/dashboard/DashboardKpiStrip";
import { DashboardFleetPanel } from "@/server_manager/components/dashboard/DashboardFleetPanel";
import { DashboardActivityPanel } from "@/server_manager/components/dashboard/DashboardActivityPanel";
import {
  computeServerCounts,
  getHostTelemetry,
} from "@/server_manager/utils/telemetryAdapter";
import { EmptyState, ErrorState, Skeleton } from "@/components/ui/States";
import { Icon } from "@/components/ui/Icon";
import { useWSStore } from "@/stores/wsStore";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";
import type { ServerResponse } from "@/server_manager/types";

export function DashboardPage() {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const {
    data: servers,
    isLoading,
    error,
    refetch: refetchServers,
  } = useServersList();
  const { data: hostBudget, refetch: refetchHostBudget } = useHostResources();
  const permissions = useFleetPermissions();
  const isWsConnected = useWSStore((s) => s.connected);

  const startServer = useStartServer();
  const stopServer = useStopServer();
  const restartServer = useRestartServer();
  const retryProvisioning = useRetryProvisioningServer();

  const [busyServerIds, setBusyServerIds] = useState<Set<string>>(() => new Set());
  const [startCooldowns, setStartCooldowns] = useState<Record<string, number>>({});
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [copiedAddressId, setCopiedAddressId] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  const serverList = useMemo(() => servers ?? [], [servers]);

  const { metricsByServerId, snapshotsByServerId } = useFleetMetrics(
    serverList,
    hostBudget,
    { historyLimit: 60 },
  );

  // Cooldown ticker while any start cooldown is active
  useEffect(() => {
    const activeCooldowns = Object.values(startCooldowns).some((until) => until > Date.now());
    if (!activeCooldowns) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [startCooldowns]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  // Real daemon health (/health)
  const canFetchHealth = typeof api?.health === "function";
  const healthQuery = useQuery({
    queryKey: queryKeys.health.daemon(),
    queryFn: () => api.health(),
    enabled: canFetchHealth,
    refetchInterval: isWsConnected ? 60_000 : 15_000,
    staleTime: 10_000,
    retry: false,
  });

  // Shared setup status cache (version fallback)
  const canFetchSetup = typeof api?.getSetupStatus === "function";
  const setupStatusQuery = useQuery({
    queryKey: ["systemStatus"],
    queryFn: () => api.getSetupStatus(),
    enabled: canFetchSetup,
    staleTime: 30_000,
    retry: false,
  });

  // Fleet health summary (/api/v1/health/dashboard)
  const canFetchHealthDashboard = typeof api?.getHealthDashboard === "function";
  const healthDashboardQuery = useQuery({
    queryKey: queryKeys.health.dashboard(),
    queryFn: () => api.getHealthDashboard(),
    enabled: canFetchHealthDashboard,
    refetchInterval: isWsConnected ? 60_000 : 15_000,
    staleTime: 10_000,
    retry: false,
  });

  // Real backups & schedules
  const canFetchBackups = typeof api?.listBackups === "function";
  const backupsQuery = useQuery({
    queryKey: queryKeys.backups.list(),
    queryFn: () => api.listBackups(),
    enabled: canFetchBackups,
    staleTime: 30_000,
    retry: false,
  });

  const schedulesQuery = useSchedulesList();
  const nextBackup = useMemo(() => {
    let next;
    let earliest = Infinity;
    for (const job of schedulesQuery.data ?? []) {
      if (!isActiveBackupSchedule(job)) continue;
      const time = parseServerDate(job.next_run_at)?.getTime();
      if (time && time > nowMs && time < earliest) {
        earliest = time;
        next = job;
      }
    }
    return next;
  }, [schedulesQuery.data, nowMs]);

  const serverNames = useMemo(() => {
    const map: Record<string, string> = {};
    for (const s of serverList) {
      map[s.server_id] = s.name;
    }
    return map;
  }, [serverList]);

  const activeServerIds = useMemo(
    () => new Set(serverList.map((s) => s.server_id)),
    [serverList],
  );

  const counts = useMemo(() => computeServerCounts(serverList), [serverList]);

  const telemetry = useMemo(
    () =>
      getHostTelemetry({
        servers: serverList,
        snapshotsByServerId,
        metricsByServerId,
        hostBudget,
        backups: backupsQuery.data ?? null,
        schedules: schedulesQuery.data ?? null,
      }),
    [
      serverList,
      snapshotsByServerId,
      metricsByServerId,
      hostBudget,
      backupsQuery.data,
      schedulesQuery.data,
    ],
  );

  function markServerBusy(serverId: string, busy: boolean) {
    setBusyServerIds((prev) => {
      const next = new Set(prev);
      if (busy) {
        next.add(serverId);
      } else {
        next.delete(serverId);
      }
      return next;
    });
  }

  function handleStart(server: ServerResponse, e?: React.MouseEvent) {
    if (e) e.stopPropagation();
    const now = Date.now();
    setNowMs(now);
    setStartCooldowns((prev) => ({ ...prev, [server.server_id]: now + 30_000 }));
    markServerBusy(server.server_id, true);

    startServer.mutate(server.server_id, {
      onSuccess: () =>
        toast("success", "Server starting", `"${server.name}" start command issued.`),
      onError: (err) => {
        setStartCooldowns((prev) => {
          const next = { ...prev };
          delete next[server.server_id];
          return next;
        });
        toast("error", "Start failed", notice(err));
      },
      onSettled: () => markServerBusy(server.server_id, false),
    });
  }

  function handleStartAll(targets: ServerResponse[]) {
    if (typeof startServer.mutateAsync !== "function") {
      for (const server of targets) {
        handleStart(server);
      }
      return;
    }
    const now = Date.now();
    setNowMs(now);
    for (const server of targets) {
      if ((startCooldowns[server.server_id] ?? 0) > now) continue;
      setStartCooldowns((prev) => ({
        ...prev,
        [server.server_id]: now + 30_000,
      }));
      markServerBusy(server.server_id, true);
      void startServer
        .mutateAsync(server.server_id)
        .then(() => {
          toast("success", "Server starting", `"${server.name}" start command issued.`);
        })
        .catch((err) => {
          setStartCooldowns((prev) => {
            const next = { ...prev };
            delete next[server.server_id];
            return next;
          });
          toast("error", "Start failed", notice(err));
        })
        .finally(() => {
          markServerBusy(server.server_id, false);
        });
    }
  }

  function handleStop(server: ServerResponse) {
    if (busyServerIds.has(server.server_id)) return;
    markServerBusy(server.server_id, true);

    stopServer.mutate(server.server_id, {
      onSuccess: () => {
        toast("info", "Server stopping", `"${server.name}" is stopping.`);
      },
      onError: (err) => {
        toast("error", "Stop failed", notice(err));
      },
      onSettled: () => markServerBusy(server.server_id, false),
    });
  }

  function handleRestart(server: ServerResponse, e?: React.MouseEvent) {
    if (e) e.stopPropagation();
    markServerBusy(server.server_id, true);

    restartServer.mutate(server.server_id, {
      onSuccess: () =>
        toast("info", "Server restarting", `"${server.name}" restart initiated.`),
      onError: (err) => toast("error", "Restart failed", notice(err)),
      onSettled: () => markServerBusy(server.server_id, false),
    });
  }

  function handleRetryProvisioning(server: ServerResponse, e?: React.MouseEvent) {
    if (e) e.stopPropagation();
    markServerBusy(server.server_id, true);

    retryProvisioning.mutate(server.server_id, {
      onSuccess: () =>
        toast("success", "Retry started", `Provisioning retry started for "${server.name}".`),
      onError: (err) => toast("error", "Retry failed", notice(err)),
      onSettled: () => markServerBusy(server.server_id, false),
    });
  }

  function handleCopyAddress(address: string, serverId: string, e: React.MouseEvent) {
    e.stopPropagation();
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(address).catch(() => {});
    }
    setCopiedAddressId(serverId);
    toast("info", "Address copied", `Copied ${address}`);
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedAddressId((prev) => (prev === serverId ? null : prev));
    }, 2000);
  }

  return (
    <div className="dashboard-workspace @container flex min-h-0 w-full flex-1 flex-col gap-4">
      <DashboardHeader
        health={healthQuery.data ?? null}
        setupVersion={setupStatusQuery.data?.version ?? null}
        healthDashboard={healthDashboardQuery.data ?? null}
        servers={serverList}
        permissions={{
          canCreate: permissions.canCreate,
          canImport: permissions.canImport,
        }}
      />

      {isLoading ? (
        <div className="space-y-4">
          <Skeleton className="h-28 w-full rounded-xl" />
          <Skeleton className="h-64 w-full rounded-xl" />
        </div>
      ) : error ? (
        <ErrorState
          message={notice(error, "Could not load the dashboard. Try again.")}
          onRetry={() => {
            void refetchServers?.();
            void refetchHostBudget?.();
          }}
        />
      ) : serverList.length === 0 ? (
        <EmptyState
          icon="server"
          title="Launch your first Minecraft server"
          description="Create a managed instance or import an existing server directory."
          action={
            permissions.canCreate || permissions.canImport ? (
              <div className="flex flex-wrap items-center justify-center gap-2.5">
                {permissions.canCreate && (
                  <Link
                    to="/servers/create"
                    className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg bg-accent-primary px-4 text-xs font-semibold text-accent-contrast-text shadow-xs transition-colors hover:bg-accent-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus"
                  >
                    <Icon name="plus" size={14} />
                    <span>Create Server</span>
                  </Link>
                )}
                {permissions.canImport && (
                  <Link
                    to="/servers/import"
                    className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-4 text-xs font-semibold text-text-primary transition-colors hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus"
                  >
                    <Icon name="upload" size={14} />
                    <span>Import Existing Server</span>
                  </Link>
                )}
              </div>
            ) : undefined
          }
        />
      ) : (
        <>
          <DashboardKpiStrip
            hostBudget={hostBudget}
            counts={counts}
            totalServers={serverList.length}
            telemetry={telemetry}
            healthDashboard={healthDashboardQuery.data ?? null}
            activeServerIds={activeServerIds}
            servers={serverList}
          />

          <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1.85fr)_minmax(19rem,1fr)] lg:[@media(min-height:40rem)]:grid-rows-[minmax(0,1fr)]">
            <section className="@container flex min-h-0 min-w-0 flex-col">
              <DashboardFleetPanel
                servers={serverList}
                metricsByServerId={metricsByServerId}
                hostBudget={hostBudget}
                busyServerIds={busyServerIds}
                startCooldowns={startCooldowns}
                nowMs={nowMs}
                copiedAddressId={copiedAddressId}
                onRefresh={() => void refetchServers()}
                canPower={permissions.canPower}
                onStart={handleStart}
                onStartAll={handleStartAll}
                onStop={handleStop}
                onRestart={handleRestart}
                onRetryProvisioning={handleRetryProvisioning}
                onCopyAddress={handleCopyAddress}
              >
                {nextBackup && (
                  <Link
                    to="/backups?tab=schedules"
                    className="mt-4 flex items-center gap-3 rounded-xl border border-border-subtle bg-surface-card px-4 py-3 hover:border-border-hover"
                  >
                    <Icon name="clock" size={18} className="shrink-0 text-text-accent" />
                    <div className="min-w-0 flex-1">
                      <h2 className="text-xs text-text-muted">Next backup</h2>
                      <div className="truncate text-sm font-medium">{nextBackup.name}</div>
                    </div>
                    <span className="text-xs text-text-accent" title={formatDateTime(nextBackup.next_run_at)}>
                      {formatRelativeTime(nextBackup.next_run_at)}
                    </span>
                    <Icon name="chevron-right" size={14} className="text-text-muted" />
                  </Link>
                )}
              </DashboardFleetPanel>
            </section>

            <section className="flex min-h-0 min-w-0 flex-col">
              <DashboardActivityPanel
                servers={serverList}
                serverNames={serverNames}
              />
            </section>
          </div>
        </>
      )}

    </div>
  );
}
