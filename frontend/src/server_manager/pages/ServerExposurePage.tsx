import { useState, useMemo, useRef, useEffect } from "react";
import { useParams } from "react-router-dom";
import { useServerDetail } from "@/server_manager/hooks/useServers";
import { useServerExposure } from "@/server_manager/hooks/useServerExposure";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useClipboard } from "@/hooks/useClipboard";
import { ServerExposureMethodSelector } from "@/server_manager/components/ServerExposureMethodSelector";
import { useSyncedDraft } from "@/server_manager/components/exposure/useSyncedDraft";
import { TargetListSection } from "@/server_manager/components/TargetListSection";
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
  ClaimAction,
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
  const [cleanupError, setCleanupError] = useState("");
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
    setCleanupError("");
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
    isPlayitSelected: draftMethod === "playit",
  });

  const disableButtonRef = useRef<HTMLButtonElement>(null);
  const modalCancelButtonRef = useRef<HTMLButtonElement>(null);

  // Render-phase state synchronization: preserve dirty user draft across background polls
  const incomingExposureKey = exposure
    ? `${scopeKey}::${exposure.method}::${exposure.desired_state}`
    : null;
  useSyncedDraft(incomingExposureKey, isMethodDirty, () => {
    if (!exposure) return;
    const effectiveMethod: ExposureMethodType =
      exposure.desired_state === "DISABLED" ? "none" : exposure.method;
    setDraftMethod(effectiveMethod);
  });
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

  const handleGenerateClaim = async (action: ClaimAction) => {
    try {
      setIsGeneratingClaim(true);
      setCleanupError("");
      await api.generateClaim(action);
      await Promise.all([refetch(), refetchAgent?.()]);
      toast("success", "Claim Link Generated", "Authorize with playit.gg to complete setup.");
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to generate claim link";
      if (err instanceof ApiError && err.code === "CONFLICT") setCleanupError(msg);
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
  const isTunnelStarting = aggregateStatus === "STARTING";
  const methodLabel = !isEnabled ? "Not Exposed"
    : exposure.method === "playit" ? "playit.gg"
    : exposure.method === "cloudflare_tcp" ? "Cloudflare TCP" : "Port Forward";
  const status = teardownPending || (isEnabled && ["ERROR", "RECLAIM_REQUIRED", "DEGRADED"].includes(aggregateStatus))
    ? "Error" : !isEnabled || isServerOfflineKnown || isPendingStart ? "Offline"
    : isServerStarting || isTunnelStarting ? "Starting"
    : aggregateStatus === "ACTIVE" ? "Active" : "Offline";
  const probeDisabledReason = isPendingStart
    ? "Tunnel will activate when the server starts — start the server before testing reachability."
    : isTunnelStarting
      ? "Tunnel is still starting — wait a moment and try again."
      : isServerOfflineKnown
        ? "Server is offline — start the server before testing reachability."
        : null;
  const publicJavaAddress = isEnabled ? javaRoute?.public_address : null;
  const testResult = reachabilityResult?.reachable === true ? "Reachable"
    : reachabilityResult?.reachable === false ? "Unreachable" : "Not tested";
  const actionClass = "inline-flex items-center gap-1.5 rounded-lg border border-border-default px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover disabled:opacity-50";
  return (
    <div className="@container mx-auto w-full max-w-6xl space-y-4">
      <section aria-label="Connection summary" data-testid="connection-summary"
        className="space-y-3 rounded-xl border border-border-subtle bg-surface-card p-4 sm:p-5">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold text-text-primary">Connection Status</h2>
          <span className="text-xs text-text-secondary">{methodLabel}</span>
          <span data-testid="tunnel-status-pill" className={`rounded-full px-2 py-0.5 text-xs font-medium ${
            status === "Active" ? "bg-status-success-bg text-status-success"
              : status === "Error" ? "bg-status-danger-bg text-status-danger"
              : status === "Starting" ? "bg-status-warning-bg text-status-warning"
              : "bg-surface-muted text-text-secondary"
          }`}>{status}</span>
          <button type="button" onClick={() => void refetch()} aria-label="Refresh status"
            className="ml-auto rounded p-1 text-text-muted hover:bg-surface-hover">
            <Icon name="restart" size={15} />
          </button>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {publicJavaAddress ? (
            <>
              <code className="min-w-0 select-all break-all text-lg font-semibold text-text-primary sm:text-xl">
                {publicJavaAddress}
              </code>
              <button type="button" className={actionClass} aria-label="Copy Java Edition public address to clipboard"
                onClick={() => copy(publicJavaAddress, "Public address copied to clipboard")}>
                <Icon name="copy" size={14} /> Copy
              </button>
            </>
          ) : (
            <p className="text-sm text-text-secondary">
              {!isEnabled ? "No managed route. LAN, VPN or manual forwarding may still work."
                : isPendingStart ? pendingStartMessage : "No public address yet."}
            </p>
          )}
          <button type="button" data-testid="test-reachability-btn" className={actionClass}
            disabled={isProbingReachability || probeDisabledReason !== null}
            title={probeDisabledReason ?? "Test from this host"}
            aria-label={probeDisabledReason ? `Test Reachability unavailable: ${probeDisabledReason}` : "Test Reachability"}
            onClick={() => void handleTestReachability()}>
            <Icon name="activity" size={14} /> {isProbingReachability ? "Testing…" : "Test"}
          </button>
          {reachabilityResult && (
            <details data-testid="reachability-result" data-probe-state={reachabilityResult.state}
              className="min-w-0 text-xs text-text-secondary open:basis-full">
              <summary className={`w-fit cursor-pointer rounded-full px-2.5 py-1 font-medium ${
                reachabilityResult.reachable ? "bg-status-success-bg text-status-success"
                  : reachabilityResult.reachable === false ? "bg-status-danger-bg text-status-danger"
                  : "bg-status-warning-bg text-status-warning"
              }`}>
                {testResult}{reachabilityResult.reachable && reachabilityResult.latency_ms != null
                  ? ` (${reachabilityResult.latency_ms} ms)` : ""}
              </summary>
              <div className="mt-2 space-y-1 break-words">
                <p>{reachabilityResult.summary || "Java TCP test from this host"}</p>
                <p>{reachabilityResult.detail || reachabilityResult.error}</p>
                <p className="font-mono">
                  {reachabilityResult.target_address} {reachabilityResult.resolved_ip}
                  {reachabilityResult.observed_at && ` · ${new Date(reachabilityResult.observed_at).toLocaleString()}`}
                </p>
                <p>{reachabilityResult.version_name}
                  {reachabilityResult.players_online != null && reachabilityResult.players_max != null
                    ? ` · ${reachabilityResult.players_online}/${reachabilityResult.players_max} players` : ""}
                </p>
              </div>
            </details>
          )}
          {!isReadOnly && (isEnabled || teardownPending) && (
            <button ref={disableButtonRef} type="button" onClick={() => setIsConfirmDisableOpen(true)}
              aria-label={teardownPending ? "Retry Route Removal" : "Disable Exposure"}
              disabled={isSettingExposureState || isSettingExposure}
              className="ml-auto rounded-lg px-3 py-1.5 text-xs font-medium text-status-danger hover:bg-status-danger-bg">
              {teardownPending ? "Retry removal" : "Disable"}
            </button>
          )}
        </div>
        {isEnabled && probeDisabledReason && (!isPendingStart || publicJavaAddress) && (
          <p role="status" className="text-xs text-text-muted">{isPendingStart ? pendingStartMessage : probeDisabledReason}</p>
        )}
        {isReclaimRequired && (
          <p role="alert" className="text-xs text-status-danger">Exposure Credentials Revoked or Invalidated</p>
        )}
        {(aggregateStatus === "ERROR" || teardownPending) && exposure?.upnp_status !== "CGNAT_DETECTED" && (
          <p role="alert" className="break-words text-xs text-status-danger">
            {exposure?.error_message || "Route unavailable"} <code>{exposure?.error_code}</code>
          </p>
        )}
        {!!exposure?.game_security_warnings?.length && (
          <aside className="flex flex-wrap items-center gap-2 text-xs text-text-secondary">
            <Icon name="alert" size={14} className="text-status-warning" />
            {exposure.game_security_warnings.join(" ")}
            <a className="font-medium text-text-accent hover:underline"
              href={`/servers/${serverId}/settings?tab=rules${activeBranch ? `&branch=${encodeURIComponent(activeBranch)}` : ""}`}>
              Settings
            </a>
          </aside>
        )}
      </section>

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

      {isLocal && !showFullControls && (
        <p data-testid="local-quick-share-banner" className="text-xs text-text-secondary">
          Share without router changes using playit.gg.{" "}
          <button type="button" className="text-text-accent hover:underline" onClick={toggleShowFullVpsControls}>
            More details
          </button>
        </p>
      )}
      <ServerExposureMethodSelector
        key={`${scopeKey}:${exposure?.method}:${exposure?.desired_state}:${exposure?.method === "port_forward" ? publicJavaAddress : ""}`}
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
        cleanupError={cleanupError}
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

      {(!isLocal || showFullControls) && (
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
          Routing details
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

      )}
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
