import { useEffect, useMemo, useState } from "react";
import { useActiveScopeRef } from "@/server_manager/hooks/useActiveScopeRef";
import { useParams, Link } from "react-router-dom";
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
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Icon } from "@/components/ui/Icon";
import {
  WINDOWS_DEFERRED_MESSAGE,
  WindowsDeferredHint,
} from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import { isModpackSupportedLoader } from "@/server_manager/utils/loaderCapabilities";
import { useFleetPermissions } from "@/server_manager/components/servers/serversUtils";
import { ServerConsole } from "@/server_manager/components/ServerConsole";
import { StartingMonitorBanner } from "@/server_manager/components/StartingMonitorBanner";
import { ProvisioningProgress } from "@/server_manager/components/ProvisioningProgress";
import { ServerVitalsRail } from "@/server_manager/components/console/ServerVitalsRail";
import { ServerRuntimeInfoPanel } from "@/server_manager/components/console/ServerRuntimeInfoPanel";
import { useServerMetrics } from "@/server_manager/hooks/useServerMetrics";
import { ApiError, createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";
import { isAttentionStatus, useAttentionAckStore } from "@/stores/attentionAckStore";
import { useOperationStore } from "@/operations/stores/operationStore";
import { useBranchRuntimeQuery } from "@/server_manager/hooks/useVersioning";
import { useServerActiveOperation } from "@/operations/hooks/useServerActiveOperation";
import { ModpackInstallWizardModal } from "@/server_manager/components/p55";
import { SafeUpgradeWizardModal } from "@/server_manager/components/p55/SafeUpgradeWizardModal";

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
  const branchCtx = useServerBranchContext();
  const activeBranch = branchCtx?.gitBacked ? branchCtx.branch : undefined;
  const isBranchView = Boolean(branchCtx?.gitBacked && branchCtx.branch !== "main");
  const permissions = useFleetPermissions();

  const effectiveServerId = serverId ?? "";
  const isMainProtected = Boolean(
    branchCtx?.gitBacked &&
      branchCtx.branch === "main" &&
      branchCtx.isMainProtected === true,
  );
  const { isServerLocked, lockLabel: activeLockLabel } =
    useServerActiveOperation(effectiveServerId);
  const { isWindowsDeferred } = useDeploymentProfile();
  const canViewExposure = permissions.canViewExposure(effectiveServerId);
  const canConsole = permissions.canConsole(effectiveServerId);
  const canPower = permissions.canPower(effectiveServerId);
  const canWrite = permissions.canWrite(effectiveServerId);

  const { data: server, isLoading, error, refetch: refetchServer } = useServerDetail(
    effectiveServerId,
    activeBranch,
  );
  const { data: runtime } = useServerRuntime(effectiveServerId, isBranchView ? activeBranch : undefined);
  const { exposure } = useServerExposure(effectiveServerId, activeBranch, {
    includeAgentAndPorts: false,
    enabled: canViewExposure,
  });
  const retryProvisioning = useRetryProvisioningServer();

  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();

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

  const branchRuntimeQuery = useBranchRuntimeQuery(effectiveServerId, activeBranch ?? "main", isBranchView);
  const branchRuntime = branchRuntimeQuery.data;
  const branchStatus = hasActiveBranchUpgradeBoot && (!branchRuntime || branchRuntime.runtime_status === "stopped")
    ? "starting"
    : branchRuntime?.runtime_status ?? "stopped";
  const { data: metrics } = useServerMetrics(effectiveServerId, activeBranch,
    branchStatus === "starting" || branchStatus === "running");

  const templatesQuery = useQuery({
    queryKey: queryKeys.versioning.dataTemplates(effectiveServerId),
    queryFn: () => api.listDataTemplates(serverId!),
    enabled: Boolean(serverId && isBranchView),
  });

  const [showDestroyConfirm, setShowDestroyConfirm] = useState(false);
  const scopeKey = JSON.stringify([serverId, activeBranch]);
  const activeScopeRef = useActiveScopeRef(scopeKey);
  const [templateScope, setTemplateScope] = useState(scopeKey);
  if (templateScope !== scopeKey) {
    setTemplateScope(scopeKey);
    setShowDestroyConfirm(false);
  }
  const [showRuntimeInfo, setShowRuntimeInfo] = useState(false);
  const [isModpackWizardOpen, setIsModpackWizardOpen] = useState(false);
  const [changeVersionOpen, setChangeVersionOpen] = useState(false);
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

  const branchTarget = serverId && activeBranch ? { serverId, branch: activeBranch, scopeKey } : null;
  type BranchTarget = NonNullable<typeof branchTarget>;
  const invalidateBranchQueries = ({ serverId, branch }: BranchTarget) => {
    queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branchRuntime(serverId, branch) });
    queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) });
    queryClient.invalidateQueries({ queryKey: queryKeys.exposure.server(serverId, branch) });
    queryClient.invalidateQueries({ queryKey: [...queryKeys.servers.detail(serverId), "runtime", branch] });
    queryClient.invalidateQueries({ queryKey: queryKeys.monitoring.metrics(serverId, branch) });
    queryClient.invalidateQueries({ queryKey: queryKeys.console.history(serverId, branch) });
  };

  const branchDestroyMutation = useMutation({
    mutationKey: ["branch-destroy", scopeKey],
    mutationFn: ({ serverId, branch }: BranchTarget) => api.destroyBranchRun(serverId, branch),
    onSuccess: (_, target) => {
      invalidateBranchQueries(target);
      if (activeScopeRef.current !== target.scopeKey) return;
      setShowDestroyConfirm(false);
      toast("success", "Branch container destroyed", `Container and export for "${target.branch}" removed.`);
    },
    onError: (err, target) => {
      if (activeScopeRef.current !== target.scopeKey) return;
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
      <div role="alert" className="notice-danger">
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

  const isBranchProvisioned = Boolean(branchRuntime?.container_provisioned);
  const status = isBranchView ? branchStatus : server.status;
  const isRunning = status === "running";
  const isStarting = status === "starting";
  const isBranchWorktreeLocked =
    isBranchView &&
    (isRunning || isStarting || Boolean(branchRuntime?.worktree_locked));
  const branchUptime =
    branchRuntime?.uptime_seconds && branchRuntime.uptime_seconds > 0
      ? branchRuntime.uptime_seconds
      : branchRuntime?.started_at
        ? Math.max(0, branchRuntimeQuery.dataUpdatedAt / 1000 - branchRuntime.started_at)
        : runtime?.uptime_seconds;

  const currentMetric =
    !showVitalsDeck && (isRunning || isStarting) && metrics?.length
      ? metrics.reduce((latest, m) => (m.timestamp > latest.timestamp ? m : latest))
      : undefined;

  const branchGamePort = branchRuntime?.port_set?.game_port;
  const supportsModpacks = isModpackSupportedLoader(server.server_type);
  const destroyDisabled = branchDestroyMutation.isPending || isServerLocked ||
    !["stopped", "crashed"].includes(branchStatus);
  const templateName = branchRuntime?.data_template_id
    ? templatesQuery.data?.find((template) => template.id === branchRuntime.data_template_id)?.name ?? "Saved template"
    : "Fresh World";
  const canRetryProvisioning = server.provisioning_retryable !== false;

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-4">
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
            className="notice-danger flex flex-wrap items-center justify-between gap-3"
          >
            <div className="flex items-center gap-2 min-w-0 flex-1">
              <Icon name="alert" size={15} className="shrink-0" />
              <div className="min-w-0">
                <strong className="text-text-primary">Server Installation Failed</strong>{" "}
                <p className="inline">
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
      <div className="flex flex-col gap-3.5 min-w-0 min-h-0 lg:flex-1">
        {incompleteModpackOp && (
          <div
            data-testid="incomplete-install-banner"
            role="status"
            className="notice-warning flex items-center justify-between gap-3"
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

        <div
          data-testid="console-live-facts-strip"
          className="flex flex-wrap items-center justify-between gap-2 text-xs"
        >
          {isBranchView && branchRuntime && (
            <div className="flex min-w-0 max-w-full flex-wrap items-center gap-1.5">
              {!isBranchProvisioned && !hasActiveBranchUpgradeBoot ? (
                <label className="inline-flex min-w-0 max-w-full items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-muted px-2.5 py-1 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover focus-within:ring-2 focus-within:ring-border-focus">
                  <span className="shrink-0">Data Template</span>
                  <select
                    aria-label="Data Template"
                    data-testid="branch-console-template-select"
                    disabled={!canPower || isServerLocked}
                    value={branchCtx!.selectedDataTemplateId}
                    onChange={(event) => branchCtx!.setSelectedDataTemplateId(event.target.value)}
                    className="min-w-0 max-w-44 truncate bg-surface-muted text-text-primary focus:outline-none"
                  >
                    <option value="">Fresh World</option>
                    {templatesQuery.data?.map((template) => (
                      <option key={template.id} value={template.id}>{template.name}</option>
                    ))}
                  </select>
                </label>
              ) : (
                <>
                  <span className="max-w-56 truncate rounded-lg border border-border-subtle bg-surface-muted px-2.5 py-1 font-medium text-text-primary" title={templateName}>
                    {templateName}
                  </span>
                  {branchGamePort && branchStatus !== "stopped" && (
                    <span data-testid="branch-console-ports" className="px-1 text-text-secondary tabular-nums">
                      Game {branchGamePort}
                    </span>
                  )}
                  {canWrite && isBranchProvisioned && (
                    <button
                      type="button"
                      data-testid="branch-console-destroy-btn"
                      disabled={destroyDisabled}
                      title={isRunning || isStarting ? "Stop the branch container before destroying it" : activeLockLabel ?? "Remove the container and its world data"}
                      onClick={() => setShowDestroyConfirm(true)}
                      className="ms-3 inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-page px-2.5 py-1 text-xs font-medium text-text-primary transition-colors enabled:hover:border-status-danger-border enabled:hover:bg-status-danger-bg enabled:hover:text-status-danger disabled:cursor-not-allowed disabled:text-text-secondary"
                    >
                      <Icon name="trash" size={12} />
                      Destroy Container
                    </button>
                  )}
                </>
              )}
            </div>
          )}
          {!isBranchView && server.status === "starting" && (
            <StartingMonitorBanner inline targetName={server.name} startedAt={server.updated_at}
              timeoutSeconds={server.effective_startup_timeout_seconds ?? server.startup_timeout_seconds ?? 600}
              onCheckNow={async () => { await refetchServer(); }} />
          )}
          {!showVitalsDeck && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 min-w-0 font-mono tabular-nums text-text-secondary">
              <span className="inline-flex items-center gap-1.5" title="Players">
                <Icon name="users" size={13} className="text-text-muted shrink-0" />
                <span>{isRunning ? currentMetric?.players ?? "—" : "—"} / {server.max_players}</span>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <Icon name="activity" size={13} className="text-text-muted shrink-0" />
                <span>{isRunning && currentMetric?.tps != null ? `${currentMetric.tps.toFixed(1)} TPS` : "— TPS"}</span>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <Icon name="cpu" size={13} className="text-text-muted shrink-0" />
                <span>{currentMetric ? `${currentMetric.cpu_percent.toFixed(1)}% CPU` : "— CPU"}</span>
              </span>
              <span className="inline-flex items-center gap-1.5" title="RAM usage">
                <Icon name="hard-drive" size={13} className="text-text-muted shrink-0" />
                <span>
                  {currentMetric && currentMetric.ram_used_mb > 0
                    ? `${(currentMetric.ram_used_mb / 1024).toFixed(1)} / ${(server.max_memory_mb / 1024).toFixed(1)} GB`
                    : `— / ${(server.max_memory_mb / 1024).toFixed(1)} GB`}
                </span>
              </span>
            </div>
          )}

          <div className="ml-auto flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              data-testid="open-runtime-info-btn"
              aria-expanded={showRuntimeInfo}
              aria-controls="server-runtime-info-panel"
              onClick={() => {
                setIsModpackWizardOpen(false);
                setShowRuntimeInfo((prev) => !prev);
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
                disabled={isWindowsDeferred || isMainProtected || isServerLocked}
                title={
                  isWindowsDeferred
                    ? WINDOWS_DEFERRED_MESSAGE
                    : isMainProtected
                      ? 'Branch "main" is protected. Switch to a working branch to install a modpack.'
                      : isServerLocked && activeLockLabel
                        ? `Locked while ${activeLockLabel.toLowerCase()}`
                        : undefined
                }
                onClick={() => {
                  if (isWindowsDeferred) return;
                  setShowRuntimeInfo(false);
                  useOperationStore.getState().closeDetails();
                  setIsModpackWizardOpen(true);
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-page px-2.5 py-1 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              >
                <Icon name="download" size={13} />
                <span>Install Modpack</span>
              </button>
            )}
            {canWrite && supportsModpacks && isWindowsDeferred && (
              <WindowsDeferredHint
                feature="Modpacks"
                testId="detail-modpack-windows-hint"
              />
            )}

            {canWrite && (
              <button
                type="button"
                data-testid="detail-open-safe-upgrade-wizard-btn"
                disabled={isWindowsDeferred || isServerLocked || isBranchWorktreeLocked}
                title={
                  isWindowsDeferred
                    ? WINDOWS_DEFERRED_MESSAGE
                    : isBranchView && (isRunning || isStarting)
                      ? "Stop the running branch container before changing versions."
                      : isBranchWorktreeLocked
                        ? "This branch worktree is locked. Stop or unlock the branch before changing versions."
                        : isServerLocked && activeLockLabel
                          ? `Locked while ${activeLockLabel.toLowerCase()}`
                          : undefined
                }
                onClick={() => {
                  if (isWindowsDeferred) return;
                  useOperationStore.getState().closeDetails();
                  setChangeVersionOpen(true);
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border-subtle bg-surface-page px-2.5 py-1 text-xs font-medium text-text-primary transition-colors hover:border-border-hover hover:bg-surface-hover disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              >
                <Icon name="version-switch" size={13} />
                <span>Change Version</span>
              </button>
            )}
            {canWrite && isWindowsDeferred && (
              <WindowsDeferredHint
                feature="Change Version"
                testId="detail-change-version-windows-hint"
              />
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

        {showRuntimeInfo && (
          <ServerRuntimeInfoPanel
            server={server}
            runtime={runtime}
            isRunning={isRunning}
            isBranchView={isBranchView}
            gamePort={isBranchView ? branchGamePort : undefined}
            rconPort={isBranchView ? branchRuntime?.port_set?.rcon_port : undefined}
          />
        )}

        <div
          className={`grid min-w-0 grid-cols-1 items-start gap-3 lg:flex-1 lg:min-h-0 lg:grid-rows-[minmax(320px,1fr)] lg:[--console-height:100%] ${
            showVitalsDeck ? "min-[1480px]:grid-cols-[minmax(0,1fr)_288px]" : ""
          }`}
        >
          <ServerConsole
            serverId={serverId}
            serverName={server.name}
            branch={activeBranch}
            serverStatus={status}
            unprovisioned={isBranchView && !isBranchProvisioned && !isStarting}
            compactHeader
            canConsole={canConsole}
            uptimeSeconds={isBranchView ? branchUptime : runtime?.uptime_seconds ?? server.uptime_seconds}
            updatedAt={isBranchView ? undefined : server.updated_at}
          />

          {showVitalsDeck && (
            <section id="server-vitals-panel" aria-label="Server vitals and players" className="@container min-w-0">
              <ServerVitalsRail
                server={server}
                serverId={serverId}
                branch={activeBranch}
                isBranchView={isBranchView}
                branchGamePort={branchGamePort}
                isRunning={isRunning}
                isStarting={isStarting}
                isCrashed={status === "crashed"}
                branchUptimeSeconds={branchUptime}
                runtime={runtime}
                metrics={metrics}
                exposure={canViewExposure ? exposure : null}
                canConsole={canConsole}
                onOpenRuntimeInfo={() => {
                  setIsModpackWizardOpen(false);
                  setShowRuntimeInfo(true);
                }}
              />
            </section>
          )}
        </div>
      </div>

      {changeVersionOpen && (
        <SafeUpgradeWizardModal key={activeBranch} serverName={server.name} serverId={effectiveServerId} isOpen onClose={() => setChangeVersionOpen(false)}
          serverMode={server.mode} serverType={server.server_type} currentMc={server.minecraft_version} />
      )}
      {supportsModpacks && (
        <ModpackInstallWizardModal
          key={activeBranch}
          serverId={serverId}
          serverName={server.name}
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
        onConfirm={() => branchTarget && !destroyDisabled && branchDestroyMutation.mutate(branchTarget)}
        onCancel={() => setShowDestroyConfirm(false)}
      />
    </div>
  );
}
