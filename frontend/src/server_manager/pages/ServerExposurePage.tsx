import { useState, useMemo, useRef, useEffect } from "react";
import { useParams } from "react-router-dom";
import { useServerDetail } from "@/server_manager/hooks/useServers";
import { useServerExposure } from "@/server_manager/hooks/useServerExposure";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useClipboard } from "@/hooks/useClipboard";
import { ServerExposureMethodSelector } from "@/server_manager/components/ServerExposureMethodSelector";
import { TargetListSection } from "@/server_manager/components/TargetListSection";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { Modal } from "@/components/ui/Modal";
import { ErrorState, ForbiddenState } from "@/components/ui/States";
import { Skeleton } from "@/components/Skeleton";
import { Icon } from "@/components/ui/Icon";
import { ApiError, createAuthenticatedApi } from "@/services/api";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { toast } from "@/stores/toastStore";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import type {
  ExposureMethodType,
  ReachabilityProbeResult,
  ClaimResponse,
} from "@/types";

export function ServerExposurePage() {
  const { serverId } = useParams<{ serverId: string }>();
  const api = useMemo(() => createAuthenticatedApi(), []);
  const { isLocal, showFullControls, toggleShowFullVpsControls } = useDeploymentProfile();
  const auth = useAuthPermissions();

  const hasManagerPerm = auth.canManageExposure(serverId);
  const isReadOnly = !hasManagerPerm;

  const branchCtx = useServerBranchContext();
  const gitBacked = Boolean(branchCtx?.gitBacked);
  const activeBranch = gitBacked ? branchCtx?.branch : undefined;
  const isNonMainBranch = Boolean(gitBacked && activeBranch && activeBranch !== "main");
  const { copy } = useClipboard();

  // Form Draft State
  const [draftMethod, setDraftMethod] = useState<ExposureMethodType>("none");
  const [isMethodDirty, setIsMethodDirty] = useState(false);
  const [isConfirmDisableOpen, setIsConfirmDisableOpen] = useState(false);
  const [isGeneratingClaim, setIsGeneratingClaim] = useState(false);
  const [isResettingAgent, setIsResettingAgent] = useState(false);
  const [claimData, setClaimData] = useState<ClaimResponse | null>(null);
  const [isProbingReachability, setIsProbingReachability] = useState(false);
  const [probeSnapshot, setProbeSnapshot] = useState<{
    routeKey: string;
    result: ReachabilityProbeResult;
  } | null>(null);
  const probeSeqRef = useRef(0);

  const scopeKey = `${serverId ?? ""}::${activeBranch ?? ""}`;
  useEffect(() => {
    probeSeqRef.current += 1;
  }, [scopeKey]);
  const [prevScopeKey, setPrevScopeKey] = useState(scopeKey);
  if (scopeKey !== prevScopeKey) {
    setPrevScopeKey(scopeKey);
    setIsProbingReachability(false);
    setProbeSnapshot(null);
    setClaimData(null);
    setIsConfirmDisableOpen(false);
    setIsMethodDirty(false);
  }

  const { data: server, isLoading: isServerLoading } = useServerDetail(
    serverId ?? "",
    activeBranch,
  );
  const {
    exposure,
    isLoading: isExposureLoading,
    isError: isExposureError,
    error: exposureError,
    refetch,
    agent,
    refetchAgent,
    setExposure,
    isSettingExposure,
    setExposureState,
    isSettingExposureState,
    createTargetAsync,
    isCreatingTarget,
    updateTargetAddressAsync,
    isUpdatingTargetAddress,
    deleteTargetAsync,
    isDeletingTarget,
  } = useServerExposure(serverId ?? "", activeBranch, {
    isPlayitSelected: draftMethod === "playit" || Boolean(claimData),
  });

  const disableButtonRef = useRef<HTMLButtonElement>(null);
  const modalCancelButtonRef = useRef<HTMLButtonElement>(null);

  // Render-phase state synchronization: preserve dirty user draft across background polls
  const [syncedExposureKey, setSyncedExposureKey] = useState<string | null>(null);
  const incomingExposureKey = exposure
    ? `${scopeKey}::${exposure.method}::${exposure.desired_state}`
    : null;
  if (exposure && !isMethodDirty && syncedExposureKey !== incomingExposureKey) {
    setSyncedExposureKey(incomingExposureKey);
    const effectiveMethod: ExposureMethodType =
      exposure.desired_state === "DISABLED" ? "none" : exposure.method;
    setDraftMethod(effectiveMethod);
  }
  if (agent?.claimed && claimData) {
    setClaimData(null);
  }
  const javaRoute = exposure?.targets.find(
    (target) => target.service_type === "java" && target.protocol === "tcp",
  );
  const routeKey = JSON.stringify([
    scopeKey, exposure?.method, exposure?.desired_state, javaRoute?.status, javaRoute?.public_address,
  ]);
  const reachabilityResult = probeSnapshot?.routeKey === routeKey ? probeSnapshot.result : null;

  const handleTestReachability = async () => {
    if (!serverId || isProbingReachability) return;
    const seq = ++probeSeqRef.current;
    try {
      setIsProbingReachability(true);
      const probed = await api.getServerExposure(serverId, activeBranch, true);
      if (seq !== probeSeqRef.current) return;
      setProbeSnapshot({
        routeKey,
        result: probed?.reachability ?? {
          reachable: null,
          target_address: "",
          error: "No Java TCP status observation was returned.",
        },
      });
    } catch (err: unknown) {
      if (seq !== probeSeqRef.current) return;
      const msg = err instanceof Error ? err.message : "Reachability probe failed";
      setProbeSnapshot({
        routeKey,
        result: { reachable: null, target_address: "", error: msg },
      });
    } finally {
      if (seq === probeSeqRef.current) {
        setIsProbingReachability(false);
      }
    }
  };

  const handleGenerateClaim = async (): Promise<ClaimResponse | void> => {
    try {
      setIsGeneratingClaim(true);
      const res = await api.generateClaim();
      setClaimData(res);
      await Promise.all([refetch(), refetchAgent?.()]);
      toast("success", "Claim Link Generated", "Authorize with playit.gg to complete setup.");
      return res;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to generate claim link";
      toast("error", "Claim Generation Failed", msg);
    } finally {
      setIsGeneratingClaim(false);
    }
  };

  const handleResetAgent = async () => {
    try {
      setIsResettingAgent(true);
      await api.resetAgent();
      await Promise.all([refetch(), refetchAgent?.()]);
      toast("success", "Agent Reset", "Playit agent credentials cleared.");
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to reset agent";
      toast("error", "Reset Failed", msg);
    } finally {
      setIsResettingAgent(false);
    }
  };

  const handleSaveExposure = (params: {
    method: ExposureMethodType;
    desired_state: "ENABLED" | "DISABLED";
    cloudflare_mode?: "quick" | "subdomain" | "tcp" | null;
    cloudflare_token?: string;
    hostname?: string;
    subdomain_prefix?: string | null;
    base_domain?: string | null;
    srv_record_enabled?: boolean;
    external_port?: number | null;
    acknowledged_warning?: boolean;
  }) => {
    setExposure(params, {
      onSuccess: () => {
        setIsMethodDirty(false);
      },
    });
  };

  const handleConfirmDisable = () => {
    setExposureState(
      { desired_state: "DISABLED" },
      {
        onSuccess: () => {
          setIsConfirmDisableOpen(false);
          setIsMethodDirty(false);
          setDraftMethod("none");
          disableButtonRef.current?.focus();
        },
      }
    );
  };

  if (isServerLoading || (isExposureLoading && !exposure)) {
    return (
      <div className="mx-auto w-full max-w-6xl space-y-4">
        <div className="flex items-center gap-3">
          <Skeleton className="h-6 w-32" />
          <Skeleton className="h-6 w-24" />
        </div>
        <div className="rounded-xl border border-border-subtle bg-surface-card p-6 space-y-4">
          <Skeleton className="h-6 w-48" />
          <Skeleton className="h-28 w-full" />
        </div>
      </div>
    );
  }

  if (isExposureError && !exposure) {
    if (exposureError instanceof ApiError && exposureError.status === 403) {
      return (
        <ForbiddenState
          title="Exposure Access Denied"
          message={exposureError.message || "You do not have permission to view network exposure for this server."}
        />
      );
    }
    return (
      <div className="mx-auto w-full max-w-6xl space-y-4" data-testid="exposure-status-unavailable">
        <div className="flex flex-wrap items-center gap-3 border-b border-border-subtle pb-4">
          <h2 className="text-xl font-bold text-text-primary">Network & Public Exposure</h2>
          <span className="inline-flex items-center rounded-full border border-status-warning-border bg-status-warning-bg px-2.5 py-0.5 text-xs font-semibold text-status-warning">
            Status Unavailable
          </span>
        </div>
        <ErrorState
          title="Exposure Status Unavailable"
          message={
            exposureError instanceof Error
              ? exposureError.message
              : "Could not load server network exposure status."
          }
          onRetry={() => {
            void refetch();
            void refetchAgent?.();
          }}
        />
      </div>
    );
  }

  const isEnabled = exposure?.desired_state === "ENABLED";
  const aggregateStatus = exposure?.aggregate_status || "DISABLED";
  const isPendingStart =
    Boolean(exposure?.pending_start) || aggregateStatus === "PENDING_START";
  const pendingStartMessage = isNonMainBranch
    ? `Saved — tunnel will activate automatically when branch "${activeBranch}" starts.`
    : "Saved — tunnel will activate automatically when this server starts.";
  const isReclaimRequired = aggregateStatus === "RECLAIM_REQUIRED";
  const teardownPending = exposure?.error_code === "EXPOSURE_TEARDOWN_PENDING";
  const network = exposure?.network_observation;
  const canManageHostAgent = !auth.user || auth.isOwner || auth.isAdmin;

  const serverStatusValue = (
    exposure?.branch_runtime_status ??
    server?.status ??
    ""
  ).toLowerCase();
  const isServerOnline = ["running", "online"].includes(serverStatusValue);
  const isServerStarting = serverStatusValue === "starting";
  const isServerOfflineKnown =
    serverStatusValue !== "" && !isServerOnline && !isServerStarting;
  const serverStatusLabel = isServerOnline
    ? "Online"
    : isServerStarting
      ? "Starting..."
      : isServerOfflineKnown
        ? "Offline"
        : "Unknown";
  const tunnelStatusLabel =
    aggregateStatus === "ACTIVE"
      ? "Active"
      : isPendingStart
        ? "Waiting to start"
        : aggregateStatus === "STARTING"
          ? "Starting..."
        : aggregateStatus === "ERROR"
          ? "Error"
          : aggregateStatus === "CLAIM_REQUIRED"
            ? "Claim required"
            : aggregateStatus === "RECLAIM_REQUIRED"
              ? "Action required"
              : aggregateStatus === "DEGRADED"
                ? "Degraded"
                : "Off";
  const isTunnelStarting = aggregateStatus === "STARTING";
  const probeDisabledReason = isPendingStart
    ? "Tunnel will activate when the server starts — start the server before testing reachability."
    : isTunnelStarting
      ? "Tunnel is still starting — wait a moment and try again."
      : isServerOfflineKnown
        ? "Server is offline — start the server before testing reachability."
        : null;
  const publicJavaAddress = javaRoute?.public_address ?? null;
  const connectionSummary = (() => {
    if (isEnabled && aggregateStatus === "ACTIVE" && publicJavaAddress) {
      return `Players can connect at ${publicJavaAddress}.`;
    }
    if (isPendingStart) {
      return pendingStartMessage;
    }
    if (isTunnelStarting) {
      return "Tunnel is still starting — the public address will appear here once it is assigned.";
    }
    if (!isEnabled) {
      return "Public exposure is off. Players can still connect over LAN, VPN, or a manually forwarded port.";
    }
    if (isServerOfflineKnown) {
      return publicJavaAddress
        ? `The tunnel is on, but the Minecraft server is offline — start the server so players can join at ${publicJavaAddress}.`
        : "The tunnel is on, but the Minecraft server is offline — start the server so players can join.";
    }
    return publicJavaAddress
      ? `Players can connect at ${publicJavaAddress} once the server is running.`
      : "Public exposure is on. The public address is still being assigned.";
  })();
  const probeState =
    reachabilityResult?.state ??
    (reachabilityResult?.reachable === true
      ? "reachable"
      : reachabilityResult?.reachable === false
        ? "unreachable"
        : null);
  const probeTone =
    probeState === "reachable"
      ? "success"
      : probeState === "unreachable"
        ? "danger"
        : "warning";

  return (
    <div className="@container mx-auto w-full max-w-6xl space-y-4">
      <header className="flex flex-col justify-between gap-3 rounded-xl border border-border-subtle bg-surface-card p-4 @3xl:flex-row @3xl:items-center sm:p-5">
        <div className="flex min-w-0 items-start gap-3">
          <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent-primary/10 text-text-accent">
            <Icon name="globe" size={18} />
          </span>
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-base font-semibold text-text-primary">Network & Public Exposure</h2>
              <StatusBadge status={aggregateStatus} />
              {gitBacked && activeBranch && (
                <span
                  data-testid="exposure-branch-badge"
                  className="inline-flex min-w-0 items-center gap-1 break-all rounded-md border border-accent-primary/30 bg-accent-primary/10 px-2.5 py-0.5 font-mono text-xs font-semibold text-accent-primary"
                >
                  <Icon name="version-branch" size={12} className="shrink-0" />
                  Branch: {activeBranch}
                </span>
              )}
            </div>
            <p className="text-xs text-text-muted">
              {isEnabled
                ? "Manage how players connect to this server over the internet."
                : "Managed provider route is off. Direct, LAN, VPN, or router ingress may still exist."}
            </p>
            <div className="flex flex-wrap items-center gap-2 pt-0.5">
              <span
                data-testid="tunnel-status-pill"
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold ${
                  tunnelStatusLabel === "Active"
                    ? "border-status-success-border bg-status-success-bg text-status-success"
                    : tunnelStatusLabel === "Error"
                      ? "border-status-danger-border bg-status-danger-bg text-status-danger"
                      : isTunnelStarting ||
                          isPendingStart ||
                          ["Claim required", "Action required", "Degraded"].includes(
                            tunnelStatusLabel,
                          )
                        ? "border-status-warning-border bg-status-warning-bg text-status-warning"
                        : "border-border-default bg-surface-page text-text-secondary"
                }`}
              >
                Tunnel: {tunnelStatusLabel}
              </span>
              <span
                data-testid="server-status-pill"
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold ${
                  isServerOnline
                    ? "border-status-success-border bg-status-success-bg text-status-success"
                    : isServerStarting
                      ? "border-status-warning-border bg-status-warning-bg text-status-warning"
                      : isServerOfflineKnown
                        ? "border-status-danger-border bg-status-danger-bg text-status-danger"
                        : "border-border-default bg-surface-page text-text-secondary"
                }`}
              >
                Minecraft Server: {serverStatusLabel}
              </span>
            </div>
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="test-reachability-btn"
            disabled={isProbingReachability || probeDisabledReason !== null}
            title={probeDisabledReason ?? undefined}
            aria-label={
              probeDisabledReason
                ? `Test Reachability unavailable: ${probeDisabledReason}`
                : "Test Reachability"
            }
            onClick={() => void handleTestReachability()}
            className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg border border-border-default bg-surface-card text-xs font-medium text-text-primary hover:bg-surface-hover disabled:opacity-50 transition-colors cursor-pointer"
          >
            <Icon name="globe" size={14} />
            <span>{isProbingReachability ? "Testing..." : "Test Reachability"}</span>
          </button>

          <button
            type="button"
            onClick={() => refetch()}
            className="p-2 rounded-lg border border-border-default bg-surface-page text-text-secondary hover:bg-surface-hover hover:text-text-primary transition-colors cursor-pointer"
            title="Refresh status"
            aria-label="Refresh status"
          >
            <Icon name="restart" size={16} />
          </button>

          {!isReadOnly && (isEnabled || teardownPending) && (
            <button
              ref={disableButtonRef}
              type="button"
              onClick={() => setIsConfirmDisableOpen(true)}
              className="px-3.5 py-2 rounded-lg border border-status-danger/40 bg-status-danger-bg text-xs font-semibold text-status-danger hover:bg-status-danger-bg/80 transition-colors shadow-xs cursor-pointer"
            >
              {teardownPending ? "Retry Route Removal" : "Disable Exposure"}
            </button>
          )}
        </div>
      </header>

      {isNonMainBranch && (
        <div
          data-testid="branch-exposure-port-set-banner"
          className="rounded-xl border border-border-default bg-surface-card p-4 text-xs shadow-2xs flex flex-wrap items-center justify-between gap-3"
        >
          <div className="space-y-1">
            <p className="font-semibold text-text-primary">
              Isolated Exposure for Branch &ldquo;{activeBranch}&rdquo;
            </p>
            {exposure?.allocated_port_set ? (
              <p className="font-mono text-text-secondary">
                Host Port Set: Game {exposure.allocated_port_set.game_port} · RCON{" "}
                {exposure.allocated_port_set.rcon_port}
                {exposure.allocated_port_set.query_port
                  ? ` · Query ${exposure.allocated_port_set.query_port}`
                  : ""}
                {exposure.branch_runtime_status
                  ? ` (Container: ${exposure.branch_runtime_status})`
                  : ""}
              </p>
            ) : (
              <p className="text-text-muted">
                Container not created / stopped — start the branch container to allocate or expose its isolated Host Port Set.
              </p>
            )}
          </div>
        </div>
      )}

      {isPendingStart && (
        <div
          data-testid="exposure-pending-start-banner"
          role="status"
          className="flex flex-wrap items-center gap-2 rounded-xl border border-status-warning-border bg-status-warning-bg p-4 text-xs"
        >
          <Icon name="info" size={16} className="shrink-0 text-status-warning" />
          <p className="font-medium text-text-secondary">{pendingStartMessage}</p>
        </div>
      )}

      {exposure?.upnp_status === "CGNAT_DETECTED" && (
        <div
          data-testid="server-cgnat-detected-banner"
          role="alert"
          className="rounded-xl border border-status-warning-border bg-status-warning-bg p-4 text-xs space-y-1"
        >
          <div className="flex items-center gap-2 font-semibold text-status-warning">
            <Icon name="alert" size={16} />
            <span>CGNAT Detected — Router Port Forwarding Unavailable</span>
          </div>
          <p className="text-text-secondary">
            Router reported private/CGNAT WAN IP{" "}
            <code className="font-mono">{exposure.detected_wan_ip || "unknown"}</code>. External traffic will be dropped by your ISP; switch to <strong>playit.gg</strong> or <strong>Cloudflare Tunnel</strong>.
          </p>
        </div>
      )}

      {exposure?.srv_record_hint && (
        <div
          data-testid="server-srv-record-helper"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-info-border bg-status-info-bg p-3.5 text-xs"
        >
          <div className="min-w-0">
            <p className="font-semibold text-status-info">Minecraft DNS SRV Record Helper</p>
            <code className="block truncate font-mono text-[11px] text-text-primary mt-0.5">
              {exposure.srv_record_hint}
            </code>
          </div>
          <button
            type="button"
            onClick={() => copy(exposure.srv_record_hint!, "SRV record copied")}
            className="inline-flex items-center gap-1 rounded-lg border border-border-default bg-surface-card px-2.5 py-1 text-xs font-medium text-text-primary hover:bg-surface-hover cursor-pointer"
          >
            <Icon name="copy" size={12} />
            Copy SRV
          </button>
        </div>
      )}

      {!!exposure?.game_security_warnings?.length && (
        <aside className="rounded-xl border border-status-warning-border bg-status-warning-bg p-4 text-xs">
          <p className="font-semibold text-status-warning">Minecraft access warnings</p>
          <ul className="mt-1 list-inside list-disc text-text-secondary">
            {exposure.game_security_warnings.map((warning) => <li key={warning}>{warning}</li>)}
          </ul>
        </aside>
      )}

      <section
        aria-label="Connection summary"
        data-testid="connection-summary"
        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border-subtle bg-surface-card p-4 text-xs"
      >
        <p className="min-w-0 text-text-secondary">
          <span className="font-semibold text-text-primary">Connection: </span>
          {connectionSummary}
        </p>
        {isEnabled && aggregateStatus === "ACTIVE" && publicJavaAddress && (
          <button
            type="button"
            onClick={() => copy(publicJavaAddress, "Public address copied to clipboard")}
            className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-border-default bg-surface-card px-2.5 py-1 text-xs font-medium text-text-primary hover:bg-surface-hover cursor-pointer"
          >
            <Icon name="copy" size={12} />
            Copy address
          </button>
        )}
      </section>

      {reachabilityResult && (
        <div
          data-testid="reachability-result"
          data-probe-state={probeState ?? undefined}
          role="status"
          className={`flex flex-wrap items-center justify-between gap-2 rounded-xl border px-4 py-3 text-xs ${
            probeTone === "success"
              ? "border-status-success-border bg-status-success-bg text-status-success"
              : probeTone === "danger"
                ? "border-status-danger-border bg-status-danger-bg text-status-danger"
                : "border-status-warning-border bg-status-warning-bg text-status-warning"
          }`}
        >
          <div className="flex flex-wrap items-center gap-2 font-medium">
            <Icon
              name={probeTone === "success" ? "check" : probeTone === "danger" ? "alert" : "info"}
              size={15}
            />
            {reachabilityResult.summary ? (
              <span>
                {reachabilityResult.summary}
                {reachabilityResult.reachable && reachabilityResult.latency_ms != null
                  ? ` · ${reachabilityResult.latency_ms}ms`
                  : ""}
                {reachabilityResult.reachable && reachabilityResult.version_name
                  ? ` · ${reachabilityResult.version_name}`
                  : ""}
                {reachabilityResult.reachable &&
                reachabilityResult.players_online != null &&
                reachabilityResult.players_max != null
                  ? ` · ${reachabilityResult.players_online}/${reachabilityResult.players_max} players`
                  : ""}
                {reachabilityResult.detail && reachabilityResult.detail !== reachabilityResult.summary
                  ? ` ${reachabilityResult.detail}`
                  : ""}
              </span>
            ) : reachabilityResult.reachable ? (
              <span>
                Java TCP Reachable from this panel host
                {reachabilityResult.latency_ms != null ? ` · ${reachabilityResult.latency_ms}ms` : ""}
                {reachabilityResult.version_name ? ` · ${reachabilityResult.version_name}` : ""}
                {reachabilityResult.players_online != null && reachabilityResult.players_max != null
                  ? ` · ${reachabilityResult.players_online}/${reachabilityResult.players_max} players`
                  : ""}
              </span>
            ) : (
              <span>
                {reachabilityResult.reachable === null
                  ? "Reachability could not be tested"
                  : "Java TCP did not respond from this panel host"}
                {reachabilityResult.error ? ` — ${reachabilityResult.error}` : ""}
              </span>
            )}
          </div>
          <span className="font-mono text-[11px] opacity-80">
            {reachabilityResult.target_address}
            {reachabilityResult.resolved_ip && ` (${reachabilityResult.resolved_ip})`}
            {reachabilityResult.observed_at && ` · ${new Date(reachabilityResult.observed_at).toLocaleString()}`}
          </span>
        </div>
      )}

      {/* Quick-Share Guidance in Local Mode vs Full Topology in VPS Mode */}
      {isLocal && !showFullControls ? (
        <div
          data-testid="local-quick-share-banner"
          className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 rounded-xl border border-border-default bg-surface-card p-4 shadow-2xs"
        >
          <div className="space-y-1">
            <div className="flex items-center gap-2 text-sm font-semibold text-text-primary">
              <Icon name="globe" size={16} className="text-accent-primary" />
              <span>Quick Share with Friends (Local Mode)</span>
            </div>
            <p className="text-xs text-text-secondary">
              Use <strong>Playit.gg</strong> or a <strong>Cloudflare Tunnel</strong> below to share this server without router port forwarding.
            </p>
          </div>
          <button
            type="button"
            onClick={toggleShowFullVpsControls}
            className="shrink-0 rounded-lg border border-border-default bg-surface-elevated px-3 py-1.5 text-xs font-medium text-text-primary hover:bg-surface-hover transition-colors cursor-pointer"
          >
            Show VPS / routing topology details
          </button>
        </div>
      ) : (
        <details
          className="group rounded-xl border border-border-subtle bg-surface-card p-4 shadow-2xs"
          open={isEnabled || aggregateStatus !== "DISABLED"}
        >
          <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus">
            <span className="flex items-center gap-2">
              <Icon name="chevron-right" size={14} className="shrink-0 text-text-muted transition-transform group-open:rotate-90" />
              <Icon name="activity" size={14} className="shrink-0 text-text-accent" />
              <span className="text-xs font-semibold text-text-secondary">
                Connection Flow &amp; Routing Topology
              </span>
            </span>
            <span className="font-mono text-xs text-text-muted">
              {server?.provider === "docker" ? "Container Port" : "Host Port"}:{" "}
              {exposure?.allocated_game_port || server?.port || 25565}
            </span>
          </summary>

        <div className="mt-3 grid grid-cols-1 items-center gap-3 @3xl:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)_auto_minmax(0,1fr)]">
          {/* Node 1: Server Runtime */}
          <div className="flex items-center gap-3 rounded-lg border border-border-subtle bg-surface-page p-3">
            <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-accent-primary/10 text-accent-primary">
              <Icon name="server" size={18} />
            </div>
            <div className="min-w-0">
              <p className="text-xs font-bold text-text-primary" data-testid="topology-node-runtime">
                {server?.provider === "docker" ? "Docker Container" : "Host Process"}
              </p>
              <p className="font-mono text-[11px] text-text-muted">
                :{exposure?.allocated_game_port || server?.port || 25565} / TCP
              </p>
            </div>
          </div>

          {/* Connector 1 */}
          <div className="hidden items-center justify-center @3xl:flex">
            <div className="flex items-center gap-1 text-text-muted">
              <div className="h-0.5 w-6 bg-border-default" />
              <Icon name="chevron-right" size={14} />
            </div>
          </div>

          {/* Node 2: Exposure Engine */}
          <div className="flex items-center gap-3 rounded-lg border border-border-subtle bg-surface-page p-3">
            <div
              data-testid="topology-node-engine-icon"
              className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-lg ${
                isEnabled && aggregateStatus === "ACTIVE"
                  ? "bg-status-success-bg text-status-success border border-status-success/30"
                  : aggregateStatus === "ERROR"
                    ? "bg-status-danger-bg text-status-danger border border-status-danger/30"
                    : isEnabled &&
                        ["STARTING", "CLAIM_REQUIRED", "RECLAIM_REQUIRED", "DEGRADED"].includes(
                          aggregateStatus,
                        )
                      ? "bg-status-warning-bg text-status-warning border border-status-warning/30"
                      : "bg-surface-elevated text-text-muted border border-border-subtle"
              }`}
            >
              <Icon name="external" size={18} />
            </div>
            <div className="min-w-0">
              <p className="text-xs font-bold text-text-primary capitalize">
                {exposure?.method === "none" ? "Local Host" : exposure?.method || "None"}
              </p>
              <p className="truncate text-[11px] text-text-muted" data-testid="topology-node-engine-status">
                {isEnabled && aggregateStatus === "ACTIVE"
                  ? "Tunnel active"
                  : aggregateStatus === "ERROR"
                    ? "Tunnel error"
                    : isEnabled && aggregateStatus === "CLAIM_REQUIRED"
                      ? "Claim required"
                      : isEnabled && isPendingStart
                        ? "Waiting to start"
                        : isEnabled && aggregateStatus === "STARTING"
                          ? "Starting..."
                        : isEnabled && aggregateStatus === "DEGRADED"
                          ? "Degraded"
                          : teardownPending
                            ? "Removal unconfirmed"
                            : "No managed route"}
              </p>
            </div>
          </div>

          {/* Connector 2 */}
          <div className="hidden items-center justify-center @3xl:flex">
            <div className="flex items-center gap-1 text-text-muted">
              <div className="h-0.5 w-6 bg-border-default" />
              <Icon name="chevron-right" size={14} />
            </div>
          </div>

          {/* Node 3: Public Internet Endpoint */}
          <div className="flex items-center gap-3 rounded-lg border border-border-subtle bg-surface-page p-3">
            <div
              className={`relative flex h-9 w-9 shrink-0 items-center justify-center rounded-lg ${
                isEnabled && aggregateStatus === "ACTIVE"
                  ? "bg-status-success-bg text-status-success border border-status-success/30"
                  : aggregateStatus === "ERROR"
                    ? "bg-status-danger-bg text-status-danger border border-status-danger/30"
                    : isEnabled &&
                        ["STARTING", "CLAIM_REQUIRED", "RECLAIM_REQUIRED", "DEGRADED"].includes(
                          aggregateStatus,
                        )
                      ? "bg-status-warning-bg text-status-warning border border-status-warning/30"
                      : "bg-surface-elevated text-text-muted border border-border-subtle"
              }`}
            >
              <Icon name="globe" size={18} />
              {isEnabled && aggregateStatus === "ACTIVE" && (
                <span className="absolute -top-0.5 -right-0.5 flex h-2 w-2">
                  <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-status-success opacity-75" />
                  <span className="relative inline-flex h-2 w-2 rounded-full bg-status-success" />
                </span>
              )}
            </div>
            <div className="min-w-0">
              <p className="text-xs font-bold text-text-primary">Provider Address</p>
              <p className="truncate font-mono text-[11px] text-text-muted" data-testid="topology-node-endpoint-status">
                {isEnabled && aggregateStatus === "ACTIVE" && exposure?.targets?.[0]?.public_address
                  ? `Reported: ${exposure.targets[0].public_address}`
                  : isEnabled && aggregateStatus === "ERROR"
                    ? "Unavailable"
                    : isEnabled
                      ? "Resolving..."
                      : teardownPending
                        ? "Removal unconfirmed"
                        : "No managed address"}
              </p>
            </div>
          </div>
        </div>
        </details>
      )}

      {/* Aggregate Error Banner */}
      {(aggregateStatus === "ERROR" || teardownPending) && (
        <div
          role="alert"
          className="p-4 rounded-xl bg-status-danger-bg border border-status-danger/30 space-y-2"
        >
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 text-status-danger font-semibold text-xs">
              <Icon name="alert" size={16} />
              <span>{exposure?.error_message || "Exposure service encountered an error"}</span>
            </div>
            {exposure?.error_code && (
              <span className="font-mono text-[10px] bg-surface-card text-status-danger border border-status-danger/30 px-2 py-0.5 rounded">
                {exposure.error_code}
              </span>
            )}
          </div>
        </div>
      )}

      {/* Token Reclaim Notice Banner */}
      {isReclaimRequired && (
        <div
          role="alert"
          className="p-4 rounded-xl bg-status-warning-bg border border-status-warning/30 space-y-1"
        >
          <div className="flex items-center gap-2 text-status-warning font-semibold text-xs">
            <Icon name="alert" size={16} />
            <span>Exposure Credentials Revoked or Invalidated</span>
          </div>
          <p className="text-xs text-text-secondary pl-6">
            The stored Cloudflare token or playit authorization is no longer valid. Please enter a fresh token or re-authorize to restore public access.
          </p>
        </div>
      )}

      {/* 1. Method Selector Card Grid & Form Panel */}
      <ServerExposureMethodSelector
        key={scopeKey}
        exposure={exposure}
        agent={agent}
        draftMethod={draftMethod}
        onSelectMethod={(m) => {
          setIsMethodDirty(true);
          setDraftMethod(m);
        }}
        onSaveExposure={handleSaveExposure}
        onGenerateClaim={handleGenerateClaim}
        onResetAgent={handleResetAgent}
        claimData={claimData}
        isUpdating={isSettingExposure || isSettingExposureState}
        isGeneratingClaim={isGeneratingClaim}
        isResettingAgent={isResettingAgent}
        isReadOnly={isReadOnly}
        canManageHostAgent={canManageHostAgent}
      />

      {/* 2. Multi-Target List Section */}
      <TargetListSection
        exposure={exposure}
        serverGamePort={exposure?.allocated_game_port || server?.port || 25565}
        onCreateTarget={async (data) => {
          await createTargetAsync(data);
        }}
        onUpdateTargetAddress={async (params) => {
          await updateTargetAddressAsync(params);
        }}
        onDeleteTarget={async (targetId) => {
          await deleteTargetAsync(targetId);
        }}
        isCreatingTarget={isCreatingTarget}
        isUpdatingTargetAddress={isUpdatingTargetAddress}
        isDeletingTarget={isDeletingTarget}
        isReadOnly={isReadOnly}
      />

      <details
        data-testid="technical-diagnostics"
        className="group rounded-xl border border-border-subtle bg-surface-card p-4 shadow-2xs"
      >
        <summary className="flex cursor-pointer items-center gap-2 rounded text-xs font-semibold text-text-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-focus">
          <Icon
            name="chevron-right"
            size={14}
            className="shrink-0 text-text-muted transition-transform group-open:rotate-90"
          />
          Technical Diagnostics
        </summary>
        <div className="mt-3 space-y-1 text-xs text-text-muted">
          <p>Service bind: Unknown (a configured port is not proof that Minecraft is listening).</p>
          <p>Docker publish: {network?.docker_publish === "not_applicable" ? "Not applicable"
            : network?.docker_publish === "observed" ? "Observed"
            : network?.docker_publish === "configured" ? "Configured, runtime not running" : "Unknown"}.</p>
          {network?.bindings.map(({ address, host_port, container_port, protocol }) => (
            <p key={`${address}:${host_port}/${protocol}:${container_port}`} className="font-mono">
              {address?.includes(":") ? `[${address}]` : address ?? "Unknown address"}:{host_port} → :{container_port}/{protocol}
            </p>
          ))}
          <p>Provider route: {teardownPending ? "Removal unconfirmed" : isEnabled ? aggregateStatus : "Off"} (desired: {isEnabled ? "On" : "Off"}).</p>
          <p>Public protocol verification: Unknown without a test from a separate network.</p>
          <p>Java uses TCP; this panel-host status probe only tests one address. Bedrock and voice require separate UDP tests; maps require a separate HTTP(S) test.</p>
          <p>UPnP reports router state only. IPv4 and IPv6 reachability differ; private/CGNAT WAN addresses do not establish a public IPv4 route.</p>
          {network?.observed_at && <p>Checked: {new Date(network.observed_at).toLocaleString()}</p>}
        </div>
      </details>

      {/* Disable Exposure Confirmation Modal */}
      <Modal
        open={isConfirmDisableOpen}
        onClose={() => {
          if (isSettingExposureState) return;
          setIsConfirmDisableOpen(false);
          disableButtonRef.current?.focus();
        }}
        title="Disable Server Exposure?"
        size="md"
        closeOnBackdrop={false}
        closeOnEscape={!isSettingExposureState}
        disableClose={isSettingExposureState}
        closeButtonAriaLabel="Close dialog"
        initialFocusRef={modalCancelButtonRef}
      >
        <div className="space-y-4">
          <p className="text-xs text-text-secondary leading-relaxed">
            Turning Server Exposure off removes only the ONX-managed provider route.
            Existing Docker port bindings stay in place. Direct, LAN, VPN, or manually forwarded router ingress may still work.
          </p>
          <div className="flex justify-end gap-3 pt-2">
            <button
              ref={modalCancelButtonRef}
              type="button"
              onClick={() => {
                setIsConfirmDisableOpen(false);
                disableButtonRef.current?.focus();
              }}
              disabled={isSettingExposureState}
              className="px-4 py-2 rounded-lg border border-border-default text-xs font-medium text-text-secondary hover:bg-surface-hover transition-colors disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleConfirmDisable}
              disabled={isSettingExposureState}
              className="px-4 py-2 rounded-lg bg-status-danger-solid hover:bg-status-danger-solid-hover text-white text-xs font-medium transition-colors disabled:opacity-50 shadow-sm"
            >
              {isSettingExposureState ? "Disabling..." : "Confirm Disable"}
            </button>
          </div>
        </div>
      </Modal>

    </div>
  );
}
