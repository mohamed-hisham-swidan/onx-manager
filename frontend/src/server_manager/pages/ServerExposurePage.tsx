import { useState, useMemo, useRef, useEffect } from "react";
import { useParams } from "react-router-dom";
import { useServerDetail } from "@/server_manager/hooks/useServers";
import { useServerExposure } from "@/server_manager/hooks/useServerExposure";
import { useActiveScopeRef } from "@/server_manager/hooks/useActiveScopeRef";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useClipboard } from "@/hooks/useClipboard";
import { ServerExposureMethodSelector } from "@/server_manager/components/ServerExposureMethodSelector";
import { useSyncedDraft } from "@/server_manager/components/exposure/useSyncedDraft";
import { TargetListSection } from "@/server_manager/components/TargetListSection";
import { Modal } from "@/components/ui/Modal";
import { ErrorState, ForbiddenState } from "@/components/ui/States";
import { Skeleton } from "@/components/Skeleton";
import { notice } from "@/server_manager/utils/notice";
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
  const [isRestartingAgent, setIsRestartingAgent] = useState(false);
  const [isResettingAgent, setIsResettingAgent] = useState(false);
  const [cleanupError, setCleanupError] = useState("");
  const [isProbingReachability, setIsProbingReachability] = useState(false);
  const [probeSnapshot, setProbeSnapshot] = useState<{
    routeKey: string;
    result: ReachabilityProbeResult;
  } | null>(null);
  const probeSeqRef = useRef(0);

  const scopeKey = `${serverId ?? ""}::${activeBranch ?? ""}`;
  const activeScopeRef = useActiveScopeRef(scopeKey);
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
    applyingMethod,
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
    } catch {
      if (seq !== probeSeqRef.current) return;
      const msg = "Could not test the route. Try again.";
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
      const msg = "Check the host agent and try again.";
      if (err instanceof ApiError && err.code === "CONFLICT") setCleanupError(msg);
      toast("error", "Claim Generation Failed", msg);
    } finally {
      setIsGeneratingClaim(false);
    }
  };

  const handleRestartAgent = async () => {
    try {
      setIsRestartingAgent(true);
      await api.restartAgent();
      await Promise.all([refetch(), refetchAgent?.()]);
      toast("success", "Agent Restarted", "Playit host agent restarted to re-establish tunnels.");
    } catch {
      toast("error", "Restart Failed", "Could not restart the playit.gg host agent.");
    } finally {
      setIsRestartingAgent(false);
    }
  };

  const handleResetAgent = async () => {
    try {
      setIsResettingAgent(true);
      await api.resetAgent();
      await Promise.all([refetch(), refetchAgent?.()]);
      toast("success", "Agent Reset", "Playit agent credentials cleared.");
    } catch {
      const msg = "Check for active routes before resetting the agent.";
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
        if (activeScopeRef.current !== scopeKey) return;
        setIsMethodDirty(false);
      },
    });
  };

  const handleConfirmDisable = () => {
    setExposureState(
      { desired_state: "DISABLED" },
      {
        onSuccess: () => {
          if (activeScopeRef.current !== scopeKey) return;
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
          message={"You do not have permission to view network exposure for this server."}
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
          message="Could not load network status. Try again."
          onRetry={() => {
            void refetch();
            void refetchAgent?.();
          }}
        />
      </div>
    );
  }

  const isEnabled = exposure?.desired_state === "ENABLED" && exposure.method !== "none";
  const aggregateStatus = exposure?.aggregate_status || "DISABLED";
  const isPendingStart =
    Boolean(exposure?.pending_start) || aggregateStatus === "PENDING_START";
  const pendingStartMessage = isNonMainBranch
    ? `Saved — tunnel will activate automatically when branch "${activeBranch}" starts.`
    : "Saved — tunnel will activate automatically when this server starts.";
  const isReclaimRequired = aggregateStatus === "RECLAIM_REQUIRED";
  const teardownPending = exposure?.error_code === "EXPOSURE_TEARDOWN_PENDING" ||
    exposure?.targets.some((t) => t.error_code === "EXPOSURE_TEARDOWN_PENDING");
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
  const failedTarget = exposure?.targets.find((target) => target.error_code);
  const errorCode = failedTarget?.error_code || exposure?.error_code || exposure?.upnp_status;
  const cgnat = exposure?.upnp_status === "CGNAT_DETECTED" || errorCode === "CGNAT_DETECTED" || errorCode === "DOUBLE_NAT_DETECTED";
  // Only extract the requested port from known router diagnostics, never echo provider text.
  const diagnostic = failedTarget?.error_message || exposure?.error_message || "";
  const requested = diagnostic.match(/^(?:Requested port |Your router refused the (?:TCP|UDP) )(\d{1,5})\b/i);
  const port = Number(requested?.[1]) || failedTarget?.local_port || exposure?.allocated_game_port || server?.port;
  const portDescription = port ? (failedTarget?.protocol.toUpperCase() || "TCP") + " " + port : "the game port";
  const failure = errorCode === "UPNP_UNSUPPORTED"
    ? "UPnP is unavailable or disabled on your router. Enter your public IP and forward " + portDescription + " manually on your router, or switch to playit.gg."
    : errorCode === "PORT_CONFLICT" ? portDescription + " is already mapped. Choose another external port."
    : errorCode === "PORT_MAPPING_REFUSED" ? "Your router refused the " + portDescription + " mapping. Check its port forwarding rules."
    : errorCode === "UPNP_TIMEOUT" ? "The router did not respond in time. Check existing mappings before retrying."
    : "Check the address and provider settings, then try again.";
  const startingMethod = applyingMethod || (isTunnelStarting ? exposure?.method : null);
  const progress = startingMethod === "playit"
    ? !agent?.claimed ? "Connecting host agent → Allocating tunnel → Checking address…"
      : javaRoute?.public_address ? "Checking address…" : "Allocating tunnel → Checking address…"
    : startingMethod === "port_forward" ? "Discovering router → Verifying WAN IP → Requesting UPnP mapping…"
    : startingMethod === "cloudflare_tcp" ? "Starting cloudflared connector…" : null;
  const methodLabel = !isEnabled ? "Not Exposed"
    : exposure.method === "playit" ? "playit.gg"
    : exposure.method === "cloudflare_tcp" ? "Cloudflare TCP" : "Port Forward";
  const status = teardownPending || (isEnabled && ["ERROR", "RECLAIM_REQUIRED", "DEGRADED"].includes(aggregateStatus))
    ? teardownPending ? "Removing" : "Error" : !isEnabled || isServerOfflineKnown || isPendingStart ? "Offline"
    : isServerStarting || isTunnelStarting ? "Starting"
    : aggregateStatus === "ACTIVE" ? "Active" : "Offline";
  const probeDisabledReason = !isEnabled ? "Enable a public route to test it." : isPendingStart
    ? "Tunnel will activate when the server starts — start the server before testing reachability."
    : isServerStarting ? "Wait for Minecraft to finish starting before testing reachability."
    : isTunnelStarting
      ? "Tunnel is still starting — wait a moment and try again."
      : isServerOfflineKnown
        ? "Server is offline — start the server before testing reachability."
        : null;
  const publicJavaAddress = isEnabled ? javaRoute?.public_address : null;
  const testResult = reachabilityResult?.reachable === true ? "Reachable"
    : reachabilityResult?.reachable === false ? "Unreachable"
    : reachabilityResult?.probe_reason === "dns_pending" ? "Waiting for DNS" : "Not tested";
  const actionClass = "inline-flex items-center gap-1.5 rounded-lg border border-border-default px-3 py-1.5 text-xs font-medium text-text-secondary hover:bg-surface-hover disabled:opacity-50";
  return (
    <div className="@container mx-auto w-full space-y-4">
      <section aria-label="Connection summary" data-testid="connection-summary"
        className="space-y-3 rounded-xl border border-border-subtle bg-surface-card p-4 sm:p-5">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold text-text-primary">Connection Status</h2>
            <span className="text-xs text-text-secondary">Configured route: {methodLabel}</span>
          {progress ? (
            <span role="status" data-testid="tunnel-status-pill" className="inline-flex items-center gap-2 text-xs text-text-secondary">
              <span className="size-3 shrink-0 rounded-full border-2 border-border-default border-t-accent-primary motion-safe:animate-spin" />
              {progress}
            </span>
          ) : <span data-testid="tunnel-status-pill" className={`rounded-full px-2 py-0.5 text-xs font-medium ${
            status === "Active" ? "bg-status-success-bg text-status-success"
              : status === "Error" ? "bg-status-danger-bg text-status-danger"
              : status === "Starting" ? "bg-status-warning-bg text-status-warning"
              : "bg-surface-muted text-text-secondary"
          }`}>{status}</span>}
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
              {teardownPending ? "The provider hasn’t confirmed removal yet." : !isEnabled ? "No managed route. LAN, VPN or manual forwarding may still work."
                : isPendingStart ? pendingStartMessage : "No public address yet."}
            </p>
          )}
          <button type="button" data-testid="test-reachability-btn" className={actionClass}
            disabled={!isEnabled || teardownPending || isProbingReachability || probeDisabledReason !== null}
              title={teardownPending ? "Wait for route removal before testing" : probeDisabledReason ?? "Test from this host"}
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
                <p>{notice(reachabilityResult.summary, "Java TCP test from this host")}</p>
                <p>{notice(reachabilityResult.detail, reachabilityResult.error ? "Check the address and try again." : "")}</p>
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
            <button ref={disableButtonRef} type="button" onClick={teardownPending ? handleConfirmDisable : () => setIsConfirmDisableOpen(true)}
              aria-label={teardownPending ? "Retry Route Removal" : "Disable Exposure"}
              disabled={isSettingExposureState || isSettingExposure}
              className="ml-auto rounded-lg px-3 py-1.5 text-xs font-medium text-status-danger hover:bg-status-danger-bg">
              {teardownPending ? "Retry removal" : "Disable"}
            </button>
          )}
        </div>
          {!isEnabled && !teardownPending && <p className="text-xs text-text-muted">{probeDisabledReason}</p>}
        {isEnabled && probeDisabledReason && (!isPendingStart || publicJavaAddress) && (
          <p role="status" className="text-xs text-text-muted">{isPendingStart ? pendingStartMessage : probeDisabledReason}</p>
        )}
        {isReclaimRequired && (
          <p role="alert" className="text-xs text-status-danger">Reconnect your provider to restore access.</p>
        )}
        {!progress && (aggregateStatus === "ERROR" || failedTarget) && !teardownPending && !cgnat && (
          <p role="alert" className="break-words text-xs text-status-danger">{failure}</p>
        )}
        {!!exposure?.game_security_warnings?.length && (
          <aside role="status" className="notice-warning flex flex-wrap items-center gap-2">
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
          className="rounded-lg border-s-2 border-border-focus bg-surface-muted px-4 py-2 text-sm flex flex-wrap items-center justify-between gap-3"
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

      {cgnat && !progress && (
        <div data-testid="server-cgnat-detected-banner" role="alert" className="notice-warning flex flex-wrap items-center justify-between gap-2 text-xs">
          <span>CGNAT detected — your ISP blocks direct port forwarding. Use playit.gg instead.</span>
          {!isReadOnly && draftMethod !== "playit" && (
            <button type="button" className={actionClass} disabled={isSettingExposure || isSettingExposureState}
              onClick={() => { setIsMethodDirty(true); setDraftMethod("playit"); }}>
              Switch to playit.gg
            </button>
          )}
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
        onRestartAgent={handleRestartAgent}
        onResetAgent={handleResetAgent}
        cleanupError={cleanupError}
        isUpdating={isSettingExposure || isSettingExposureState}
        isGeneratingClaim={isGeneratingClaim}
        isRestartingAgent={isRestartingAgent}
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
          <p>Provider route: {teardownPending ? "Removal unconfirmed" : isEnabled ? status : "Off"} (desired: {isEnabled ? "On" : "Off"}).</p>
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
