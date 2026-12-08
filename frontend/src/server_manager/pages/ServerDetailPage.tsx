import { useEffect, useMemo, useState } from "react";
import { useParams, Link, useNavigate } from "react-router-dom";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  useServerDetail,
  useServerRuntime,
  useRetryProvisioningServer,
} from "@/server_manager/hooks/useServers";
import { useServerExposure } from "@/server_manager/hooks/useServerExposure";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { subscribeChannels, unsubscribeChannels } from "@/hooks/useWebSocket";
import { Skeleton } from "@/components/Skeleton";
import { ErrorState } from "@/components/ui/States";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Icon } from "@/components/ui/Icon";
import { isModpackSupportedLoader } from "@/server_manager/utils/loaderCapabilities";
import { useFleetPermissions } from "@/server_manager/components/servers/serversUtils";
import { ServerConsole } from "@/server_manager/components/ServerConsole";
import { StartingMonitorBanner } from "@/server_manager/components/StartingMonitorBanner";
import { ProvisioningProgress } from "@/server_manager/components/ProvisioningProgress";
import { ServerVitalsRail } from "@/server_manager/components/console/ServerVitalsRail";
import { ServerDiagnosticsDrawer } from "@/server_manager/components/console/ServerDiagnosticsDrawer";
import { useServerMetrics } from "@/server_manager/hooks/useServerMetrics";
import { ApiError, createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";
import { isAttentionStatus, useAttentionAckStore } from "@/stores/attentionAckStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useServerActiveOperation } from "@/operations/hooks/useServerActiveOperation";
import { ModpackInstallWizardModal } from "@/server_manager/components/p55";

const DISMISSED_INCOMPLETE_INSTALL_KEY = "onx_dismissed_incomplete_install_v1";
const CONSOLE_VITALS_OPEN_KEY = "onx_console_vitals_open_v1";

function readVitalsOpenPreference(): boolean {
  try {
    if (typeof window === "undefined" || !window.localStorage) return true;
    const raw = window.localStorage.getItem(CONSOLE_VITALS_OPEN_KEY);
    if (raw === "false") return false;
    if (raw === "true") return true;
  } catch {
    // ignore
  }
  return true;
}

function readDismissedIncompleteIds(): Set<string> {
  try {
    if (typeof window === "undefined" || !window.localStorage) return new Set();
    const raw = window.localStorage.getItem(DISMISSED_INCOMPLETE_INSTALL_KEY);
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((id): id is string => typeof id === "string"));
  } catch {
    return new Set();
  }
}

function persistDismissedIncompleteId(opId: string): void {
  try {
    if (typeof window === "undefined" || !window.localStorage) return;
    const ids = readDismissedIncompleteIds();
    ids.add(opId);
    window.localStorage.setItem(
      DISMISSED_INCOMPLETE_INSTALL_KEY,
      JSON.stringify(Array.from(ids).slice(-50)),
    );
  } catch {
    // ignore storage errors
  }
}

export function ServerDetailPage() {
  const { serverId } = useParams<{ serverId: string }>();
  const navigate = useNavigate();
  const branchCtx = useServerBranchContext();
  const activeBranch = branchCtx?.gitBacked ? branchCtx.branch : undefined;
  const isBranchView = Boolean(branchCtx?.gitBacked && branchCtx.branch !== "main");
  const permissions = useFleetPermissions();

  const effectiveServerId = serverId ?? "";
  const isMainProtected = Boolean(branchCtx?.gitBacked && branchCtx.branch === "main");
  const { isServerLocked, lockLabel: activeLockLabel } =
    useServerActiveOperation(effectiveServerId);
  const canViewExposure = permissions.canViewExposure(effectiveServerId);
  const canConsole = permissions.canConsole(effectiveServerId);
  const canPower = permissions.canPower(effectiveServerId);
  const canWrite = permissions.canWrite(effectiveServerId);

  const { data: server, isLoading, error, refetch: refetchServer } = useServerDetail(
    effectiveServerId,
    activeBranch,
  );
  const { data: runtime } = useServerRuntime(isBranchView ? "" : effectiveServerId);
  const { data: metrics } = useServerMetrics(isBranchView ? "" : effectiveServerId);
  const { exposure } = useServerExposure(effectiveServerId, activeBranch, {
    includeAgentAndPorts: false,
    enabled: canViewExposure,
  });
  const retryProvisioning = useRetryProvisioningServer();

  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();

  const healthStatusQuery = useQuery({
    queryKey: queryKeys.health.serverStatus(effectiveServerId),
    queryFn: () => api.getServerHealthStatus(effectiveServerId),
    enabled:
      Boolean(effectiveServerId) &&
      !isBranchView &&
      typeof api.getServerHealthStatus === "function",
    staleTime: 30_000,
    retry: false,
  });

  const operations = useOperationStore((s) => s.operations);
  const hasActiveBranchUpgradeBoot = useMemo(() => {
    if (!isBranchView || !activeBranch || !effectiveServerId) return false;
    return Object.values(operations).some((op) => {
      if (op.type !== "SERVER_UPGRADE" || op.target_id !== effectiveServerId) {
        return false;
      }
      if (
        op.status === "COMPLETED" ||
        op.status === "FAILED" ||
        op.status === "CANCELLED" ||
        op.status === "TIMED_OUT"
      ) {
        return false;
      }
      const hgStep = op.steps?.find((s) => s.step_id === "HEALTH_GATE");
      const hgActive =
        op.current_step_id === "HEALTH_GATE" ||
        Boolean(
          hgStep &&
            (hgStep.status === "IN_PROGRESS" ||
              (hgStep.status as string) === "RUNNING"),
        );
      if (!hgActive) return false;
      const opBranch =
        (typeof hgStep?.context?.branch === "string" && hgStep.context.branch) ||
        (typeof op.metadata?.branch === "string" && op.metadata.branch) ||
        null;
      return opBranch === activeBranch;
    });
  }, [operations, isBranchView, activeBranch, effectiveServerId]);

  const branchRuntimeQuery = useQuery({
    queryKey: queryKeys.versioning.branchRuntime(effectiveServerId, branchCtx?.branch ?? "main"),
    queryFn: () => api.getBranchRuntime(serverId!, branchCtx!.branch),
    enabled: Boolean(serverId && isBranchView),
    refetchInterval: hasActiveBranchUpgradeBoot ? 1500 : 5000,
  });
  const branchRuntime = branchRuntimeQuery.data ?? null;

  const templatesQuery = useQuery({
    queryKey: queryKeys.versioning.dataTemplates(effectiveServerId),
    queryFn: () => api.listDataTemplates(serverId!),
    enabled: Boolean(serverId && isBranchView),
  });

  const [selectedTemplateId, setSelectedTemplateId] = useState("");
  const [showDestroyConfirm, setShowDestroyConfirm] = useState(false);
  const [isDiagnosticsOpen, setIsDiagnosticsOpen] = useState(false);
  const [isModpackWizardOpen, setIsModpackWizardOpen] = useState(false);
  const [showVitalsDeck, setShowVitalsDeck] = useState<boolean>(readVitalsOpenPreference);

  const toggleVitalsDeck = () => {
    setShowVitalsDeck((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(CONSOLE_VITALS_OPEN_KEY, String(next));
      } catch {
        // ignore
      }
      return next;
    });
  };
  const [dismissedIncompleteIds, setDismissedIncompleteIds] = useState<Set<string>>(() =>
    readDismissedIncompleteIds(),
  );

  const serverOpsQuery = useQuery({
    queryKey: ["operations", "list", "server", effectiveServerId],
    queryFn: () =>
      api.listOperations({
        target_type: "server",
        target_id: effectiveServerId,
        limit: 10,
      }),
    enabled:
      Boolean(effectiveServerId) &&
      !isBranchView &&
      typeof api.listOperations === "function",
    staleTime: 15_000,
    retry: false,
  });

  const incompleteModpackOp = useMemo(() => {
    if (isBranchView || isServerLocked || !effectiveServerId) return null;
    const storeOps = Object.values(operations).filter(
      (op) =>
        op.target_type === "server" &&
        op.target_id === effectiveServerId &&
        op.type === "MODPACK_INSTALL",
    );
    const listedOps = (serverOpsQuery.data ?? []).filter(
      (op) => op.type === "MODPACK_INSTALL",
    );
    const combinedById = new Map<
      string,
      { id: string; status: string; created_at: string }
    >();
    for (const op of listedOps) {
      combinedById.set(op.id, op);
    }
    for (const op of storeOps) {
      combinedById.set(op.id, op);
    }
    const sorted = Array.from(combinedById.values()).sort(
      (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at),
    );
    const latest = sorted[0];
    if (!latest) return null;
    if (
      latest.status !== "CANCELLED" &&
      latest.status !== "FAILED" &&
      latest.status !== "TIMED_OUT"
    ) {
      return null;
    }
    if (dismissedIncompleteIds.has(latest.id)) return null;
    return latest;
  }, [
    isBranchView,
    isServerLocked,
    effectiveServerId,
    operations,
    serverOpsQuery.data,
    dismissedIncompleteIds,
  ]);

  const invalidateBranchQueries = () => {
    if (!serverId || !branchCtx?.branch) return;
    queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.branchRuntime(serverId, branchCtx.branch),
    });
    queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.branches(serverId),
    });
    queryClient.invalidateQueries({
      queryKey: queryKeys.console.history(serverId, branchCtx.branch),
    });
  };

  const branchStartMutation = useMutation({
    mutationFn: () =>
      api.startBranchRun(
        serverId!,
        branchCtx!.branch,
        selectedTemplateId ? { data_template_id: selectedTemplateId } : undefined,
      ),
    onSuccess: () => {
      invalidateBranchQueries();
      toast("success", "Branch container started", `Branch "${branchCtx!.branch}" is starting.`);
    },
    onError: (err) => {
      toast("error", "Start failed", err instanceof Error ? err.message : "Failed to start branch container.");
    },
  });

  const branchDestroyMutation = useMutation({
    mutationFn: () => api.destroyBranchRun(serverId!, branchCtx!.branch),
    onSuccess: () => {
      setShowDestroyConfirm(false);
      invalidateBranchQueries();
      toast("success", "Branch container destroyed", `Container and export for "${branchCtx!.branch}" removed.`);
    },
    onError: (err) => {
      setShowDestroyConfirm(false);
      toast("error", "Destroy failed", err instanceof Error ? err.message : "Failed to destroy branch container.");
    },
  });

  const acknowledgeAttention = useAttentionAckStore((s) => s.acknowledge);
  const clearAttention = useAttentionAckStore((s) => s.clearServer);

  useEffect(() => {
    if (!serverId || isBranchView) return;
    const channel = `metrics:${serverId}`;
    subscribeChannels([channel]);
    return () => unsubscribeChannels([channel]);
  }, [serverId, isBranchView]);

  // Dismiss the dashboard crash/attention banner once the user opens the server console
  useEffect(() => {
    if (!effectiveServerId || isBranchView || !server) return;
    if (isAttentionStatus(server.status)) {
      acknowledgeAttention(effectiveServerId, server.status, server.updated_at ?? "");
    } else if (server.status === "starting" || server.status === "running") {
      clearAttention(effectiveServerId);
    }
  }, [
    effectiveServerId,
    isBranchView,
    server,
    acknowledgeAttention,
    clearAttention,
  ]);

  if (!serverId) {
    return (
      <div className="rounded-xl border border-status-danger-border bg-status-danger-bg p-6 text-sm text-status-danger">
        No server ID specified.
      </div>
    );
  }

  if (isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-4 w-96" />
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="bg-surface-card rounded-xl border border-border-subtle p-4">
              <Skeleton className="h-4 w-16 mb-2" />
              <Skeleton className="h-6 w-24" />
            </div>
          ))}
        </div>
      </div>
    );
  }

  const isNotFound = error instanceof ApiError && error.status === 404;

  if (error && !isNotFound) {
    return (
      <ErrorState
        message={error instanceof Error ? error.message : "Failed to load server details"}
        onRetry={() => {
          if (typeof refetchServer === "function") {
            void refetchServer();
          }
        }}
      />
    );
  }

  if (isNotFound || !server) {
    return (
      <div className="rounded-xl border border-border-subtle bg-surface-card p-6 text-center">
        <h2 className="text-lg font-semibold text-text-primary">Server not found</h2>
        <p className="mt-2 text-sm text-text-muted">
          This server does not exist or may have been deleted.
        </p>
        <Link
          to="/servers"
          className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-2 text-sm font-medium text-accent-contrast-text hover:bg-accent-hover transition-colors"
        >
          Back to Servers
        </Link>
      </div>
    );
  }

  const activeTestRun = branchRuntime?.active_test_run ?? null;
  const isTestRunView = Boolean(isBranchView && activeTestRun);
  const isBranchProvisioned = Boolean(branchRuntime?.container_provisioned);
  const rawBranchStatus = branchRuntime?.runtime_status ?? "stopped";
  const branchStatus =
    isTestRunView && rawBranchStatus === "stopped"
      ? activeTestRun?.status === "running"
        ? "running"
        : "starting"
      : hasActiveBranchUpgradeBoot && rawBranchStatus === "stopped"
        ? "starting"
        : rawBranchStatus;
  const isRunning = isBranchView
    ? branchStatus === "running" || branchStatus === "starting"
    : server.status === "running";

  const currentMetric =
    !isBranchView && isRunning && metrics?.length
      ? metrics.reduce((latest, m) => (m.timestamp > latest.timestamp ? m : latest))
      : undefined;

  const branchGamePort = branchRuntime?.port_set?.game_port;
  const supportsModpacks = isModpackSupportedLoader(server.server_type);
  const isBranchBusy = branchStartMutation.isPending || branchDestroyMutation.isPending;
  const canRetryProvisioning = server.provisioning_retryable !== false;

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-4">
      {server.status === "starting" && (
        <StartingMonitorBanner
          targetName={server.name}
          startedAt={server.updated_at}
          timeoutSeconds={server.startup_timeout_seconds ?? 120}
          onCheckNow={async () => {
            if (typeof refetchServer === "function") {
              await refetchServer();
            }
          }}
        />
      )}

      {server.status === "provisioning" && (
        <ProvisioningProgress
          serverId={effectiveServerId}
          serverName={server.name}
          serverType={server.server_type}
          minecraftVersion={server.minecraft_version}
          mode={server.mode}
          port={server.port}
          initialSnapshot={server.provisioning_progress ?? null}
          enablePollingFallback
          onOpenConsole={() => {
            void refetchServer();
          }}
        />
      )}

      {server.status === "provisioning_failed" && (
        <div className="space-y-3">
          <div
            data-testid="provisioning-failed-banner"
            role="alert"
            className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-danger-border bg-status-danger-bg px-4 py-3 text-sm"
          >
            <div className="flex items-start gap-2.5 min-w-0">
              <Icon name="alert" size={18} className="mt-0.5 shrink-0 text-status-danger" />
              <div className="min-w-0">
                <p className="font-semibold text-status-danger">Server Installation Failed</p>
                <p className="text-xs text-text-secondary break-words">
                  {server.provisioning_error ||
                    "The server installer did not finish cleanly. Retry provisioning to resume setup."}
                </p>
              </div>
            </div>
            {canRetryProvisioning && (
              <button
                type="button"
                data-testid="detail-retry-provisioning-btn"
                disabled={retryProvisioning.isPending}
                onClick={() => retryProvisioning.mutate(serverId)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-status-danger px-3.5 py-1.5 text-xs font-semibold text-accent-contrast-text hover:opacity-90 disabled:opacity-50 transition-opacity cursor-pointer shrink-0"
              >
                <Icon name="restart" size={14} />
                {retryProvisioning.isPending ? "Retrying..." : "Retry Provisioning"}
              </button>
            )}
          </div>
          {server.provisioning_progress && (
            <ProvisioningProgress
              serverId={effectiveServerId}
              serverName={server.name}
              serverType={server.server_type}
              minecraftVersion={server.minecraft_version}
              mode={server.mode}
              port={server.port}
              initialSnapshot={server.provisioning_progress}
              retryable={canRetryProvisioning}
              retrying={retryProvisioning.isPending}
              onRetryProvisioning={() => retryProvisioning.mutate(serverId)}
            />
          )}
        </div>
      )}

      {/* Full-Width Terminal-First Console Workspace */}
      <div className="flex flex-col gap-3.5 min-w-0 min-h-0">
        {incompleteModpackOp && (
          <div
            data-testid="incomplete-install-banner"
            role="status"
            className="flex items-center justify-between gap-3 rounded-xl border border-status-warning-border bg-status-warning-bg px-3.5 py-2.5 text-xs text-text-primary"
          >
            <div className="flex items-center gap-2 min-w-0">
              <Icon name="alert" size={14} className="shrink-0 text-status-warning" />
              <span className="text-text-secondary">
                Last modpack install didn&apos;t finish — some files may be incomplete.
              </span>
            </div>
            <button
              type="button"
              data-testid="dismiss-incomplete-install-btn"
              aria-label="Dismiss incomplete install notice"
              onClick={() => {
                persistDismissedIncompleteId(incompleteModpackOp.id);
                setDismissedIncompleteIds((prev) => {
                  const next = new Set(prev);
                  next.add(incompleteModpackOp.id);
                  return next;
                });
              }}
              className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-text-muted hover:bg-surface-hover hover:text-text-primary transition-colors cursor-pointer"
            >
              <Icon name="x" size={14} />
            </button>
          </div>
        )}

        {isBranchView && (
          <div
            data-testid="branch-console-lifecycle-card"
            className="rounded-xl border border-border-subtle bg-surface-card px-3.5 py-2.5 shadow-2xs flex flex-wrap items-center justify-between gap-3"
          >
            <div className="flex flex-wrap items-center gap-2.5 text-xs">
              <span className="inline-flex items-center gap-1 rounded-md border border-accent-primary/30 bg-accent-primary/10 px-2 py-0.5 font-mono font-semibold text-accent-primary">
                Branch: {branchCtx!.branch}
              </span>
              <StatusBadge
                status={
                  isBranchProvisioned || hasActiveBranchUpgradeBoot || isTestRunView
                    ? branchStatus
                    : "stopped"
                }
              />
              {isTestRunView && (
                <span
                  data-testid="branch-compatibility-test-badge"
                  className="inline-flex items-center gap-1 rounded-full border border-status-info-border bg-status-info-bg px-2 py-0.5 text-[11px] font-semibold text-status-info"
                >
                  Compatibility Test Run
                </span>
              )}
              <span className="font-medium text-text-secondary">
                {isTestRunView
                  ? branchStatus === "running"
                    ? "Compatibility Test Container Running (Read-Only)"
                    : "Compatibility Test Container Starting (Read-Only)..."
                  : hasActiveBranchUpgradeBoot && !isBranchProvisioned
                    ? "Booting Upgraded Branch Container..."
                    : !isBranchProvisioned
                      ? "Unprovisioned"
                      : branchStatus === "running"
                        ? "Isolated Container Running"
                        : branchStatus === "starting"
                          ? "Isolated Container Starting..."
                          : branchStatus === "crashed"
                            ? "Isolated Container Crashed"
                            : "Isolated Container Stopped (Data Preserved)"}
              </span>
              {branchRuntime?.port_set && (
                <span
                  data-testid="branch-console-ports"
                  className="font-mono text-[11px] text-text-muted"
                >
                  Ports: Game {branchRuntime.port_set.game_port}
                  {branchRuntime.port_set.rcon_port != null
                    ? ` · RCON ${branchRuntime.port_set.rcon_port}`
                    : ""}
                  {branchRuntime.port_set.query_port != null
                    ? ` · Query ${branchRuntime.port_set.query_port}`
                    : ""}
                </span>
              )}
            </div>

            {isBranchProvisioned && !isTestRunView && canWrite && (
              <button
                type="button"
                data-testid="branch-console-destroy-btn"
                disabled={isBranchBusy || isServerLocked || branchStatus === "running" || branchStatus === "starting"}
                title={
                  branchStatus === "running" || branchStatus === "starting"
                    ? "Stop the branch container before destroying it"
                    : isServerLocked && activeLockLabel
                      ? `Locked while ${activeLockLabel.toLowerCase()}`
                      : "Remove container, export directory, and release ports"
                }
                onClick={() => setShowDestroyConfirm(true)}
                className="inline-flex items-center gap-1 rounded-lg border border-status-danger-border bg-status-danger-bg px-2.5 py-1 text-xs font-medium text-status-danger hover:opacity-90 disabled:opacity-50 cursor-pointer"
              >
                <Icon name="trash" size={12} />
                Destroy Container
              </button>
            )}
          </div>
        )}

        {/* Compact Live Facts & Quick Actions Strip */}
        <div
          data-testid="console-live-facts-strip"
          className="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-border-subtle bg-surface-card px-3.5 py-2 shadow-2xs text-xs"
        >
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 min-w-0 font-mono tabular-nums text-text-secondary">
            <span className="inline-flex items-center gap-1.5">
              <Icon name="users" size={13} className="text-text-muted shrink-0" />
              <span>
                {!isBranchView && isRunning && currentMetric?.players != null
                  ? `${currentMetric.players} / ${server.max_players}`
                  : `0 / ${server.max_players}`}
              </span>
            </span>
            <span className="inline-flex items-center gap-1.5">
              <Icon name="activity" size={13} className="text-text-muted shrink-0" />
              <span>
                {!isBranchView && isRunning && currentMetric?.tps != null
                  ? `${currentMetric.tps.toFixed(1)} TPS`
                  : "— TPS"}
              </span>
            </span>
            <span className="inline-flex items-center gap-1.5">
              <Icon name="cpu" size={13} className="text-text-muted shrink-0" />
              <span>
                {currentMetric ? `${currentMetric.cpu_percent.toFixed(1)}% CPU` : "— CPU"}
              </span>
            </span>
            <span className="inline-flex items-center gap-1.5">
              <Icon name="hard-drive" size={13} className="text-text-muted shrink-0" />
              <span>
                {currentMetric && currentMetric.ram_used_mb > 0
                  ? `${(currentMetric.ram_used_mb / 1024).toFixed(1)} / ${(server.max_memory_mb / 1024).toFixed(1)} GB`
                  : `— / ${(server.max_memory_mb / 1024).toFixed(1)} GB`}
              </span>
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5 shrink-0">
            <button
              type="button"
              data-testid="open-diagnostics-drawer-btn"
              onClick={() => {
                setIsModpackWizardOpen(false);
                useOperationStore.getState().closeDrawer();
                setIsDiagnosticsOpen(true);
              }}
              className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-muted px-2.5 py-1 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover cursor-pointer"
            >
              <Icon name="info" size={13} />
              <span>Runtime Info</span>
            </button>

            {canWrite && supportsModpacks && (
              <button
                type="button"
                data-testid="detail-open-modpack-wizard-btn"
                disabled={isMainProtected || isServerLocked}
                title={
                  isMainProtected
                    ? 'Branch "main" is protected. Switch to a working branch to install a modpack.'
                    : isServerLocked && activeLockLabel
                      ? `Locked while ${activeLockLabel.toLowerCase()}`
                      : undefined
                }
                onClick={() => {
                  setIsDiagnosticsOpen(false);
                  useOperationStore.getState().closeDrawer();
                  setIsModpackWizardOpen(true);
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-page px-2.5 py-1 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              >
                <Icon name="download" size={13} />
                <span>Install Modpack</span>
              </button>
            )}

            {canWrite && (
              <button
                type="button"
                data-testid="detail-open-safe-upgrade-wizard-btn"
                disabled={isServerLocked}
                title={
                  isServerLocked && activeLockLabel
                    ? `Locked while ${activeLockLabel.toLowerCase()}`
                    : undefined
                }
                onClick={() =>
                  navigate(
                    `/servers/${effectiveServerId}/settings?tab=lifecycle&action=change-version${
                      isBranchView && activeBranch
                        ? `&branch=${encodeURIComponent(activeBranch)}`
                        : ""
                    }`,
                  )
                }
                className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-page px-2.5 py-1 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              >
                <Icon name="restart" size={13} />
                <span>Change Version</span>
              </button>
            )}

            <button
              type="button"
              data-testid="toggle-vitals-panel-btn"
              aria-expanded={showVitalsDeck}
              aria-controls="server-vitals-panel"
              onClick={toggleVitalsDeck}
              className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-page px-2.5 py-1 text-xs font-medium text-text-secondary transition-colors hover:border-border-hover hover:bg-surface-hover hover:text-text-primary cursor-pointer"
            >
              <Icon name={showVitalsDeck ? "chevron-up" : "chevron-down"} size={13} />
              <span>{showVitalsDeck ? "Hide Vitals" : "Show Vitals"}</span>
            </button>
          </div>
        </div>

        {/* Full-Width Console Terminal (Zero redundant outer card border) */}
        <div className="min-w-0 min-h-0 flex flex-col">
          {isBranchView && !isBranchProvisioned && !hasActiveBranchUpgradeBoot && !isTestRunView ? (
            <div
              data-testid="branch-container-unprovisioned-state"
              className="flex flex-1 flex-col items-center justify-center rounded-xl border border-dashed border-border-default bg-surface-card p-8 text-center min-h-[360px]"
            >
              <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-full bg-accent-primary/10 text-accent-primary">
                <Icon name="server" size={24} />
              </div>
              <h3 className="text-base font-semibold text-text-primary">
                No container created for branch &ldquo;{branchCtx!.branch}&rdquo; yet
              </h3>
              <p className="mt-1.5 max-w-md text-xs text-text-muted">
                Branch containers run in full isolation from main using this branch&apos;s own
                worktree configuration and plugins. Choose optional world data and provision a
                container when ready to test.
              </p>

              <div className="mt-5 flex flex-wrap items-center justify-center gap-3">
                <label className="flex items-center gap-2 text-xs text-text-secondary">
                  <span>Data Template</span>
                  <select
                    aria-label="Data template"
                    data-testid="branch-console-template-select"
                    value={selectedTemplateId}
                    onChange={(e) => setSelectedTemplateId(e.target.value)}
                    className="rounded-lg border border-border-default bg-surface-page px-2.5 py-1.5 text-xs text-text-primary focus:border-accent-primary focus:outline-none"
                  >
                    <option value="">Fresh World</option>
                    {(templatesQuery.data ?? []).map((tpl) => (
                      <option key={tpl.id} value={tpl.id}>
                        {tpl.name}
                      </option>
                    ))}
                  </select>
                </label>

                {canPower && (
                  <button
                    type="button"
                    data-testid="branch-console-create-start-btn"
                    disabled={isBranchBusy || isServerLocked}
                    onClick={() => branchStartMutation.mutate()}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-2 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 cursor-pointer shadow-xs"
                  >
                    <Icon name="play" size={14} />
                    {branchStartMutation.isPending
                      ? "Creating & Starting..."
                      : "Create & Start Branch Container"}
                  </button>
                )}
              </div>
            </div>
          ) : (
            <ServerConsole
              serverId={serverId}
              serverName={server.name}
              branch={activeBranch}
              serverStatus={isBranchView ? branchStatus : server.status}
              tps={isBranchView ? null : currentMetric?.tps}
              players={isBranchView ? undefined : currentMetric?.players}
              maxPlayers={server.max_players}
              provider={isBranchView ? "docker" : server.provider}
              host={
                isBranchView
                  ? branchGamePort
                    ? "localhost"
                    : undefined
                  : server.deployment_host
              }
              port={
                isBranchView
                  ? branchGamePort ?? undefined
                  : server.deployment_port ?? server.port
              }
              compactHeader
              canConsole={canConsole}
              readOnly={isTestRunView}
              readOnlyBadge={isTestRunView ? "Compatibility Test Run" : undefined}
              uptimeSeconds={runtime?.uptime_seconds ?? server.uptime_seconds}
              updatedAt={server.updated_at}
            />
          )}
        </div>

        {/* Collapsible Vitals & Players Deck Below Terminal */}
        {showVitalsDeck && (
          <section id="server-vitals-panel" aria-label="Server vitals and players" className="min-w-0">
            <ServerVitalsRail
              server={server}
              serverId={serverId}
              branch={activeBranch}
              isBranchView={isBranchView}
              branchGamePort={branchGamePort}
              isRunning={isRunning}
              runtime={runtime}
              metrics={metrics}
              exposure={exposure}
              healthStatus={healthStatusQuery.data}
              canConsole={canConsole}
              onOpenDiagnostics={() => {
                setIsModpackWizardOpen(false);
                useOperationStore.getState().closeDrawer();
                setIsDiagnosticsOpen(true);
              }}
            />
          </section>
        )}
      </div>

      <ServerDiagnosticsDrawer
        open={isDiagnosticsOpen}
        onClose={() => setIsDiagnosticsOpen(false)}
        server={server}
        runtime={runtime}
        exposure={exposure}
      />

      {supportsModpacks && (
        <ModpackInstallWizardModal
          serverId={serverId}
          branch={activeBranch}
          serverStatus={server?.status}
          serverMode={server?.mode}
          isOpen={isModpackWizardOpen}
          onClose={() => setIsModpackWizardOpen(false)}
        />
      )}

      <ConfirmDialog
        open={showDestroyConfirm}
        title={`Destroy container for branch "${branchCtx?.branch ?? ""}"?`}
        description="This permanently removes the branch container, its exported server files, and its allocated port set. Git commits and branches are not affected."
        confirmLabel="Destroy Container"
        variant="danger"
        onConfirm={() => branchDestroyMutation.mutate()}
        onCancel={() => setShowDestroyConfirm(false)}
      />
    </div>
  );
}
