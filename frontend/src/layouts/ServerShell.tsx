import {
  useEffect,
  useState,
  Suspense,
  useContext,
  useMemo,
  useCallback,
  useRef,
} from "react";
import { Outlet, useLocation, useParams, Link, useNavigate } from "react-router-dom";
import { QueryClientContext, useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { TopBar } from "@/components/layout/TopBar";
import { Sidebar } from "@/components/layout/Sidebar";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { LoadingBar } from "@/components/ui/LoadingBar";
import { Toaster } from "@/components/ui/Toaster";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { RouteFallback } from "@/components/ui/RouteFallback";
import { Icon } from "@/components/ui/Icon";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { LoaderBadge } from "@/components/ui/LoaderBadge";
import { Chip } from "@/components/ui/Chip";
import { Button } from "@/components/ui/Button";
import { InlineConfirmButton } from "@/components/ui/InlineConfirmButton";
import { OperationDetailsModal } from "@/operations/components/OperationDetailsModal";
import { useOperationStore } from "@/operations/stores/operationStore";
import {
  isOperationActiveStatus,
  useServerActiveOperation,
} from "@/operations/hooks/useServerActiveOperation";
import { useOperationPoller } from "@/operations/hooks/useOperationPoller";
import { useUIStore } from "@/stores/uiStore";
import { useClipboard } from "@/hooks/useClipboard";
import { subscribeChannels, unsubscribeChannels } from "@/hooks/useWebSocket";
import * as serverHooks from "@/server_manager/hooks/useServers";
import {
  useServerDetail,
  useStartServer,
  useStopServer,
  useRestartServer,
} from "@/server_manager/hooks/useServers";
import { ServerIcon } from "@/server_manager/components/ServerIcon";
import {
  resolveJoinAddress,
  useFleetPermissions,
} from "@/server_manager/components/servers/serversUtils";
import { resolveAccessAddress } from "@/server_manager/utils/accessAddress";
import { getServerCapabilities } from "@/server_manager/utils/serverCapabilities";
import { resolveServerMode } from "@/server_manager/utils/serverMode";
import { STATUS_MAP, type ServerMode } from "@/server_manager/types";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { UpgradePinnedBanner } from "@/server_manager/components/p55/UpgradePinnedBanner";
import { SafeUpgradeWizardModal } from "@/server_manager/components/p55/SafeUpgradeWizardModal";
import { LiveSyncBanner } from "@/server_manager/components/versioning/LiveSyncBanner";
import { ConflictResolutionModal } from "@/server_manager/components/versioning/ConflictResolutionModal";
import { isLiveSyncConflictError } from "@/server_manager/utils/liveSync";
import { useServerExposure } from "@/server_manager/hooks/useServerExposure";
import { toast } from "@/stores/toastStore";
import { useBranchRuntimeQuery } from "@/server_manager/hooks/useVersioning";

function useSafeServersList() {
  const queryClient = useContext(QueryClientContext);
  let fn: unknown;
  try {
    fn = (serverHooks as Record<string, unknown>).useServersList;
  } catch {
    fn = undefined;
  }
  if (typeof fn !== "function") {
    return { data: undefined };
  }
  if (!queryClient && !(fn as { _isMockFunction?: boolean })._isMockFunction) {
    return { data: undefined };
  }
  return (fn as () => {
    data?: Array<{
      server_id: string;
      name: string;
      status: string;
      port?: number;
      server_type?: string;
      mode?: ServerMode;
    }>;
  })();
}

type SwitcherServer = {
  server_id: string;
  name: string;
  status: string;
  server_type?: string;
  mode?: ServerMode;
};

const SUCCESS_SERVER_STATUSES = new Set(["running", "online"]);
const DANGER_SERVER_STATUSES = new Set([
  "crashed",
  "broken",
  "error",
  "provisioning_failed",
]);
const WARNING_SERVER_STATUSES = new Set([
  "starting",
  "stopping",
  "provisioning",
]);

function serverStatusDotClass(status: string): string {
  const normalized = status.toLowerCase();
  if (SUCCESS_SERVER_STATUSES.has(normalized)) return "bg-status-success";
  if (DANGER_SERVER_STATUSES.has(normalized)) return "bg-status-danger";
  if (WARNING_SERVER_STATUSES.has(normalized)) return "bg-status-warning";
  return "bg-text-muted/35 ring-1 ring-inset ring-border-strong";
}

function getSwitcherItemTextClass(itemName: string, activeName: string): string {
  if (itemName.length <= Math.max(activeName.length, 8)) {
    return "text-sm leading-5";
  }
  if (itemName.length <= Math.max(activeName.length + 5, 14)) {
    return "text-xs leading-4";
  }
  return "text-[11px] leading-4";
}

function ServerSwitcher({
  serverId,
  serverName,
  servers,
  currentSubPath,
  search,
}: {
  serverId: string;
  serverName: string;
  servers: SwitcherServer[];
  currentSubPath: string;
  search: string;
}) {
  const navigate = useNavigate();
  const [isOpen, setIsOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const otherServers = useMemo(
    () => servers.filter((s) => s.server_id !== serverId),
    [servers, serverId],
  );

  useEffect(() => {
    if (!isOpen) return;

    function handleMouseDown(event: MouseEvent) {
      if (
        containerRef.current &&
        !containerRef.current.contains(event.target as Node)
      ) {
        setIsOpen(false);
      }
    }

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setIsOpen(false);
      }
    }

    document.addEventListener("mousedown", handleMouseDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handleMouseDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [isOpen]);

  function handleSwitch(targetId: string) {
    if (!targetId || targetId === serverId) {
      setIsOpen(false);
      return;
    }

    const targetServer = servers.find((s) => s.server_id === targetId);
    const targetCaps = targetServer?.server_type
      ? getServerCapabilities(targetServer.server_type)
      : null;
    const targetMode = targetServer ? resolveServerMode(targetServer.mode) : null;
    const baseSegment = currentSubPath.split("/")[0];
    const restSegment = currentSubPath.includes("/")
      ? currentSubPath.slice(currentSubPath.indexOf("/"))
      : "";
    let nextSubPath = currentSubPath;
    if (baseSegment === "mods" && targetCaps && !targetCaps.supportsMods) {
      nextSubPath = targetCaps.supportsPlugins
        ? `plugins${restSegment}`
        : "console";
    } else if (
      baseSegment === "plugins" &&
      targetCaps &&
      !targetCaps.supportsPlugins
    ) {
      nextSubPath = targetCaps.supportsMods
        ? `mods${restSegment}`
        : "console";
    } else if (baseSegment === "versioning" && targetMode === "simple") {
      nextSubPath = "console";
    }

    const nextParams = new URLSearchParams(search);
    nextParams.delete("branch");
    const nextSearch = nextParams.toString();
    setIsOpen(false);
    navigate(
      `/servers/${targetId}/${nextSubPath}${
        nextSearch ? `?${nextSearch}` : ""
      }`,
    );
  }

  return (
    <div
      ref={containerRef}
      data-testid="server-switcher-anchor"
      className={`relative inline-flex min-w-0 items-center gap-1.5 px-2 py-0.5 transition-colors has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-border-focus ${
        isOpen
          ? "rounded-t-md rounded-b-none border border-border-subtle bg-surface-card"
          : "rounded-md border border-transparent hover:border-border-subtle hover:bg-surface-hover"
      }`}
    >
      <h1 className="truncate text-lg sm:text-xl font-bold tracking-tight text-text-primary">
        {serverName}
      </h1>

      <button
        type="button"
        data-testid="server-switcher-trigger"
        aria-haspopup="menu"
        aria-expanded={isOpen}
        aria-label="Switch server"
        onClick={() => setIsOpen((open) => !open)}
        className="inline-flex h-5 w-5 shrink-0 items-center justify-center text-text-muted transition-colors hover:text-text-primary focus-visible:outline-hidden after:absolute after:inset-0 after:content-['']"
      >
        <Icon
          name="chevron-down"
          size={14}
          className={`transition-transform ${isOpen ? "rotate-180" : ""}`}
        />
      </button>

      {isOpen && (
        <div
          role="menu"
          data-testid="server-switcher-menu"
          className="absolute left-0 right-0 top-full -mt-px z-40 w-full overflow-hidden rounded-b-md rounded-t-none border border-border-subtle bg-surface-card shadow-lg divide-y divide-border-subtle"
        >
          {otherServers.map((s) => {
            const statusLabel = STATUS_MAP[s.status]?.label ?? s.status;
            return (
              <button
                key={s.server_id}
                type="button"
                role="menuitem"
                title={`${s.name} — ${statusLabel}`}
                onClick={() => handleSwitch(s.server_id)}
                className={`flex w-full items-center justify-between gap-2 px-2 py-1.5 text-left font-semibold tracking-tight text-text-primary transition-colors hover:bg-surface-hover focus-visible:bg-surface-hover focus-visible:outline-hidden ${getSwitcherItemTextClass(s.name, serverName)}`}
              >
                <span className="min-w-0 flex-1 truncate">{s.name}</span>
                <span
                  aria-hidden="true"
                  className={`h-2 w-2 shrink-0 rounded-full ${serverStatusDotClass(s.status)}`}
                />
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function ServerShell() {
  const { serverId } = useParams<{ serverId: string }>();
  const navigate = useNavigate();
  const sidebarOpen = useUIStore((s) => s.sidebarOpen);
  const setMobileSidebarOpen = useUIStore((s) => s.setMobileSidebarOpen);
  const activeDetailsId = useOperationStore((s) => s.activeDetailsId);
  const closeDetails = useOperationStore((s) => s.closeDetails);
  const openDetails = useOperationStore((s) => s.openDetails);
  const setOperation = useOperationStore((s) => s.setOperation);
  const location = useLocation();
  const { copy } = useClipboard();
  const permissions = useFleetPermissions();

  const serversQuery = useSafeServersList();
  const servers = useMemo(() => serversQuery?.data ?? [], [serversQuery?.data]);

  const urlBranch = new URLSearchParams(location.search).get("branch");
  const persistedBranch =
    typeof window !== "undefined" && serverId
      ? window.localStorage.getItem(`onx.selectedBranch.${serverId}`)
      : null;
  const candidateBranch = urlBranch || persistedBranch || "main";

  const { data: server, isLoading: isServerLoading } = useServerDetail(
    serverId!,
    candidateBranch !== "main" ? candidateBranch : undefined,
  );
  const cachedListServer = useMemo(
    () => (serverId ? servers.find((s) => s.server_id === serverId) ?? null : null),
    [servers, serverId],
  );
  const effectiveServerType = server?.server_type ?? cachedListServer?.server_type;
  const { supportsMods, supportsPlugins } = getServerCapabilities(effectiveServerType);
  const serverMode = resolveServerMode(server?.mode ?? cachedListServer?.mode);

  const api = useMemo(() => createAuthenticatedApi(), []);
  const branchesQuery = useQuery({
    queryKey: queryKeys.versioning.branches(serverId ?? ""),
    queryFn: () => api.getServerBranches(serverId!),
    enabled: !!serverId && serverMode === "advanced",
  });
  const branches = useMemo(() => branchesQuery.data ?? [], [branchesQuery.data]);
  const gitBacked = branches.some((branch) => branch.worktree_path != null);

  const selectedBranch = gitBacked
    ? branches.length > 0 && !branches.some((branch) => branch.name === candidateBranch)
      ? "main"
      : candidateBranch
    : "main";
  const isNonMainBranch = gitBacked && selectedBranch !== "main";

  const queryClient = useQueryClient();
  const { data: branchRuntime } = useBranchRuntimeQuery(serverId ?? "", selectedBranch, isNonMainBranch);
  const templateScope = JSON.stringify([serverId, selectedBranch]);
  const [selectionScope, setSelectionScope] = useState(templateScope);
  const [selectedDataTemplateId, setSelectedDataTemplateId] = useState("");
  if (selectionScope !== templateScope) {
    setSelectionScope(templateScope);
    setSelectedDataTemplateId("");
  }

  const mainBranchRecord = branches.find((b) => b.name === "main") ?? null;
  const mainIsProtected = mainBranchRecord?.is_protected === true;
  const mainHeadSha = mainBranchRecord?.head_commit_id ?? null;

  const refreshStateQuery = useQuery({
    queryKey: queryKeys.versioning.refresh(serverId ?? ""),
    queryFn: () =>
      typeof api.getRefreshState === "function"
        ? api.getRefreshState(serverId!)
        : Promise.resolve(null),
    enabled: !!serverId && serverMode === "advanced" && gitBacked,
  });
  const liveCommitSha = refreshStateQuery.data?.live_commit_sha ?? null;
  const mainHasUnapplied = Boolean(
    mainHeadSha && mainHeadSha !== liveCommitSha,
  );

  const changesQuery = useQuery({
    queryKey: queryKeys.versioning.liveChanges(serverId ?? "", selectedBranch),
    queryFn: () => api.scanLiveChanges(serverId!, selectedBranch),
    enabled: !!serverId && gitBacked && (isNonMainBranch || !mainIsProtected),
  });
  const dirty = gitBacked && (isNonMainBranch || !mainIsProtected) &&
    Boolean(changesQuery.data?.changes?.length);
  const [pendingPowerKind, setPendingPowerKind] = useState<"start" | "restart" | null>(null);
  const powerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!pendingPowerKind) return;
    const close = (event: Event) => {
      if (!powerRef.current?.contains(event.target as Node)) setPendingPowerKind(null);
    };
    document.addEventListener("pointerdown", close);
    return () => document.removeEventListener("pointerdown", close);
  }, [pendingPowerKind]);
  const [pendingPowerBusy, setPendingPowerBusy] = useState(false);
  const [conflictOpen, setConflictOpen] = useState(false);
  const [conflictWasRestart, setConflictWasRestart] = useState(false);

  // Subscribe to per-server status channel so Viewer/Console roles get live state updates
  useEffect(() => {
    if (!serverId) return;
    const channel = `server:${serverId}`;
    subscribeChannels([channel]);
    return () => unsubscribeChannels([channel]);
  }, [serverId]);

  // Hydrate active server operations on mount / server switch so F5 reload restores TopBar, lock, and operation details.
  useEffect(() => {
    if (!serverId || typeof api.listOperations !== "function") return;
    let cancelled = false;
    void Promise.resolve(
      api.listOperations({ target_type: "server", target_id: serverId, limit: 15 }),
    )
      .then((ops) => {
        if (cancelled || !Array.isArray(ops)) return;
        const activeOps = ops.filter((op) => isOperationActiveStatus(op.status));
        for (const summary of activeOps) {
          const existing = useOperationStore.getState().operations[summary.id];
          if (!existing) {
            setOperation({
              id: summary.id,
              type: summary.type,
              target_type: summary.target_type,
              target_id: summary.target_id,
              actor_id: null,
              status: summary.status,
              idempotency_key: null,
              current_step_id: summary.current_step_id,
              last_event_seq: summary.last_event_seq,
              failure_code: summary.failure_code,
              error_message: summary.error_message,
              cancellation_requested: summary.status === "CANCEL_REQUESTED",
              timeout_seconds: 900,
              created_at: summary.created_at,
              started_at: summary.started_at,
              finished_at: summary.finished_at,
              elapsed_ms: summary.elapsed_ms,
              steps: [],
              metadata: {},
            });
          }
          if (typeof api.getOperation === "function") {
            void Promise.resolve(api.getOperation(summary.id))
              .then((detail) => {
                if (!cancelled && detail) {
                  setOperation(detail);
                }
              })
              .catch(() => {
                // Best-effort detail hydration
              });
          }
        }
      })
      .catch(() => {
        // Non-blocking hydration
      });
    return () => {
      cancelled = true;
    };
  }, [api, serverId, setOperation]);

  const {
    activeOperation: activeLifecycleOp,
    isServerLocked,
    lockLabel: activeLockLabel,
  } = useServerActiveOperation(serverId);

  // Single shared poller keeps hydrated active lifecycle ops fresh even when the details modal is closed.
  useOperationPoller(activeLifecycleOp?.id, Boolean(activeLifecycleOp));

  const invalidateBranchLifecycle = (_: unknown, _error: unknown, target: { id: string; branch: string }) => {
    const { id, branch } = target;
    queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branchRuntime(id, branch) });
    queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branches(id) });
    queryClient.invalidateQueries({ queryKey: queryKeys.exposure.server(id, branch) });
    queryClient.invalidateQueries({ queryKey: [...queryKeys.servers.detail(id), "runtime", branch] });
    queryClient.invalidateQueries({ queryKey: queryKeys.console.history(id, branch) });
    queryClient.invalidateQueries({ queryKey: queryKeys.monitoring.metrics(id, branch) });
  };
  const branchTarget = { id: serverId!, branch: selectedBranch };
  const branchStartMutation = useMutation({
    mutationFn: ({ id, branch, template }: typeof branchTarget & { template?: string }) =>
      template ? api.startBranchRun(id, branch, { data_template_id: template }) : api.startBranchRun(id, branch),
    onSettled: invalidateBranchLifecycle,
    onError: (err) => {
      toast(
        "error",
        "Branch start failed",
        err instanceof Error ? err.message : "Failed to start branch container.",
      );
    },
  });

  const branchStopMutation = useMutation({
    mutationFn: ({ id, branch }: typeof branchTarget) => api.stopBranchRun(id, branch),
    onSettled: invalidateBranchLifecycle,
    onError: (err) => {
      toast(
        "error",
        "Branch stop failed",
        err instanceof Error ? err.message : "Failed to stop branch container.",
      );
    },
  });

  const branchRestartMutation = useMutation({
    mutationFn: async ({ id, branch }: typeof branchTarget) => {
      await api.stopBranchRun(id, branch);
      return api.startBranchRun(id, branch);
    },
    onSettled: invalidateBranchLifecycle,
    onError: (err) => {
      toast(
        "error",
        "Branch restart failed",
        err instanceof Error ? err.message : "Failed to restart branch container.",
      );
    },
  });

  const [branchDraft, setBranchDraft] = useState<string | null>(null);
  const [pendingBranch, setPendingBranch] = useState<{ from: string; to: string } | null>(null);
  const selectBranch = useCallback(
    (nextBranch: string) => {
      if (typeof window !== "undefined" && serverId) {
        try {
          window.localStorage.setItem(
            `onx.selectedBranch.${serverId}`,
            nextBranch,
          );
        } catch {
          // Storage can be unavailable in privacy-restricted contexts.
        }
      }
      const params = new URLSearchParams(location.search);
      if (nextBranch === "main") {
        params.delete("branch");
      } else {
        params.set("branch", nextBranch);
      }
      const search = params.toString();
      navigate(
        { pathname: location.pathname, search: search ? `?${search}` : "" },
        { replace: true },
      );
    },
    [location.pathname, location.search, navigate, serverId],
  );

  const branchContextValue = useMemo(
    () => ({
      branch: selectedBranch,
      setBranch: selectBranch,
      setBranchDraft,
      selectedDataTemplateId,
      setSelectedDataTemplateId,
      gitBacked,
      serverMode,
      isMainProtected: mainIsProtected,
    }),
    [selectedBranch, selectedDataTemplateId, selectBranch, gitBacked, serverMode, mainIsProtected],
  );

  const startMutation = useStartServer();
  const stopMutation = useStopServer();
  const restartMutation = useRestartServer();

  const [copiedAddress, setCopiedAddress] = useState(false);

  useEffect(() => {
    setMobileSidebarOpen(false);
  }, [location.pathname, setMobileSidebarOpen]);

  const getSectionTitle = () => {
    const path = location.pathname;
    if (path.includes("/files")) return "Files";
    if (path.includes("/network")) return "Network & Exposure";
    if (path.includes("/backups")) return "Backups";
    if (path.includes("/mods/marketplace")) return "Mod Marketplace";
    if (path.includes("/plugins/marketplace")) return "Plugin Marketplace";
    if (path.includes("/mods")) return "Mods";
    if (path.includes("/plugins")) return "Plugins";
    if (path.includes("/versioning")) return "Git & Versioning";
    if (path.includes("/activity")) return "Change History";
    if (path.includes("/settings")) return "Settings";
    return "Console";
  };
  const currentSection = getSectionTitle();

  const searchPath = new URLSearchParams(location.search).get("path") || "";
  const searchFile =
    new URLSearchParams(location.search).get("file") ||
    new URLSearchParams(location.search).get("edit") ||
    "";
  const resolvedPath =
    searchPath ||
    (searchFile.includes("/")
      ? searchFile.substring(0, searchFile.lastIndexOf("/"))
      : "");
  const filePathParts =
    currentSection === "Files" ? resolvedPath.split("/").filter(Boolean) : [];
  const fileName = searchFile ? searchFile.split("/").pop() : "";

  const effectiveServerId = serverId || "";
  const resolvedServerName = server?.name || cachedListServer?.name || null;
  const isResolvingServerName = !resolvedServerName && isServerLoading;
  const serverName = resolvedServerName || "Server";
  const canPowerServer = permissions.canPower(effectiveServerId);
  const canWriteServer = permissions.canWrite(effectiveServerId);
  const canAccessFiles = permissions.canFiles(effectiveServerId);
  const canViewExposure = permissions.canViewExposure(effectiveServerId);
  const { exposure } = useServerExposure(
    effectiveServerId,
    isNonMainBranch ? selectedBranch : undefined,
    {
      includeAgentAndPorts: false,
      enabled: Boolean(effectiveServerId) && canViewExposure,
    },
  );

  // Canonical playable join address (filters Docker 172.16-31.x.x & 0.0.0.0; honors public_address)
  const branchGamePort = branchRuntime?.port_set?.game_port;
  const branchOnline = branchRuntime?.container_provisioned &&
    ["running", "starting"].includes(branchRuntime.runtime_status);
  const publicAddress = exposure?.desired_state === "ENABLED" &&
    exposure.aggregate_status === "ACTIVE" && (!isNonMainBranch || branchOnline)
    ? exposure.targets.find((target) => target.service_type === "java" && target.status === "ACTIVE")?.public_address
    : null;
  const mainFallbackServer = server
    ? (exposure !== undefined ? { ...server, public_address: null } : server)
    : null;
  const resolvedMainAccess = mainFallbackServer ? resolveAccessAddress(mainFallbackServer) : null;
  const fallbackMainJoin = mainFallbackServer ? resolveJoinAddress(mainFallbackServer) : null;
  const serverAddress = publicAddress || (isNonMainBranch
    ? (branchOnline && branchGamePort ? `localhost:${branchGamePort}` : "")
    : resolvedMainAccess?.address ?? fallbackMainJoin?.address ?? "");
  const isHeaderAddressPublic = Boolean(
    publicAddress ||
      (!isNonMainBranch &&
        (resolvedMainAccess?.kind === "playit" ||
          resolvedMainAccess?.kind === "cloudflare" ||
          fallbackMainJoin?.isPublic)),
  );

  const handleCopyAddress = () => {
    if (!serverAddress) return;
    void copy(serverAddress, "Join address copied to clipboard");
    setCopiedAddress(true);
    setTimeout(() => setCopiedAddress(false), 2000);
  };

  const activeStatus = isNonMainBranch
    ? (branchRuntime?.runtime_status || "stopped")
    : (server?.status || cachedListServer?.status || "stopped");
  const isStatusRunning = activeStatus === "running" || activeStatus === "RUNNING";
  const isStatusStarting = activeStatus === "starting" || activeStatus === "STARTING";
  const isRunning = isStatusRunning;
  const isStarting = isStatusStarting;
  const canStop = isRunning || isStarting;
  const isStopping = activeStatus === "stopping" || activeStatus === "STOPPING";
  const isTransitioning = isNonMainBranch
    ? isStarting ||
      isStopping ||
      branchStartMutation.isPending ||
      branchStopMutation.isPending ||
      branchRestartMutation.isPending
    : isStarting ||
      isStopping ||
      server?.status === "provisioning" ||
      startMutation.isPending ||
      stopMutation.isPending ||
      restartMutation.isPending;

  const withBranch = useCallback(
    (path: string) =>
      isNonMainBranch ? `${path}?branch=${encodeURIComponent(selectedBranch)}` : path,
    [isNonMainBranch, selectedBranch],
  );

  const buildFilesPathUrl = useCallback(
    (dirPath?: string) => {
      const params = new URLSearchParams();
      if (dirPath) params.set("path", dirPath);
      if (isNonMainBranch) {
        params.set("branch", selectedBranch);
      } else if (urlBranch) {
        params.set("branch", urlBranch);
      }
      const currentParams = new URLSearchParams(location.search);
      const view = currentParams.get("view") || currentParams.get("mode");
      if (view === "live-state" || view === "live_state") {
        params.set("view", "live-state");
      }
      const qs = params.toString();
      return `/servers/${serverId}/files${qs ? `?${qs}` : ""}`;
    },
    [isNonMainBranch, location.search, selectedBranch, serverId, urlBranch],
  );

  const availableServers = useMemo(() => {
    const list = [...servers];
    if (server && !list.some((s) => s.server_id === server.server_id)) {
      list.unshift(server);
    }
    return list;
  }, [servers, server]);

  const currentSubPath =
    location.pathname.split(`/servers/${effectiveServerId}/`)[1] ||
    (location.pathname.endsWith(`/servers/${effectiveServerId}`)
      ? "console"
      : location.pathname.split("/").pop() || "console");

  const canConsoleView = permissions.canConsoleView
    ? permissions.canConsoleView(effectiveServerId)
    : permissions.canConsole(effectiveServerId);
  const canFilesNav = canAccessFiles || Boolean(permissions.canViewLogs?.(effectiveServerId));
  const canSettingsNav = permissions.canSettings
    ? permissions.canSettings(effectiveServerId)
    : permissions.canWrite(effectiveServerId);
  const canPluginsView = permissions.canViewPlugins
    ? permissions.canViewPlugins(effectiveServerId)
    : permissions.canManagePlugins(effectiveServerId);
  const canExposureView = permissions.canViewExposure(effectiveServerId);
  const canBackupsView = permissions.canViewBackups
    ? permissions.canViewBackups(effectiveServerId)
    : true;
  const canVersioningView = permissions.canViewVersioning
    ? permissions.canViewVersioning(effectiveServerId)
    : Boolean(permissions.canManageVersioning);

  const navPills = [
    ...(canConsoleView
      ? [{ id: "console", label: "Console", path: withBranch(`/servers/${effectiveServerId}/console`), icon: "terminal" as const }]
      : []),
    ...(canFilesNav
      ? [{ id: "files", label: "Files", path: withBranch(`/servers/${effectiveServerId}/files`), icon: "folder" as const }]
      : []),
    ...(canPluginsView && supportsPlugins
      ? [{ id: "plugins", label: "Plugins", path: withBranch(`/servers/${effectiveServerId}/plugins`), icon: "plugin" as const }]
      : []),
    ...(canPluginsView && supportsMods
      ? [{ id: "mods", label: "Mods", path: withBranch(`/servers/${effectiveServerId}/mods`), icon: "mod" as const }]
      : []),
    ...(serverMode === "advanced" && canVersioningView
      ? [{ id: "versioning", label: "Git & Versioning", path: withBranch(`/servers/${effectiveServerId}/versioning`), icon: "version-branch" as const }]
      : []),
    ...(canExposureView
      ? [{ id: "network", label: "Network & Exposure", path: withBranch(`/servers/${effectiveServerId}/network`), icon: "network" as const }]
      : []),
    ...(canBackupsView
      ? [{ id: "backups", label: "Backups", path: `/servers/${effectiveServerId}/backups`, icon: "backup" as const }]
      : []),
    { id: "activity", label: "Change History", path: withBranch(`/servers/${effectiveServerId}/activity`), icon: "clock" as const },
    ...(canSettingsNav
      ? [{ id: "settings", label: "Settings", path: withBranch(`/servers/${effectiveServerId}/settings`), icon: "settings" as const }]
      : []),
  ];

  const pendingSettings = server?.pending_settings_branch;
  const hasPendingSettings =
    !isNonMainBranch &&
    Boolean(pendingSettings && pendingSettings.status === "pending");

  const [changeVersionOpen, setChangeVersionOpen] = useState(false);

  async function handleRetryOperation(opId: string) {
    const op = useOperationStore.getState().operations[opId];
    if (!op || op.target_type !== "server" || !op.target_id) return;
    const opBranch =
      typeof op.metadata?.branch === "string" && op.metadata.branch !== "main"
        ? op.metadata.branch
        : isNonMainBranch
          ? selectedBranch
          : undefined;
    const branchParam = opBranch ? `&branch=${encodeURIComponent(opBranch)}` : "";
    closeDetails();
    if (op.type === "SERVER_UPGRADE" || op.type === "PREPARE_UPGRADE_TEST") {
      if (op.target_id === effectiveServerId) {
        if (opBranch && opBranch !== selectedBranch) {
          selectBranch(opBranch);
        }
        setChangeVersionOpen(true);
      } else {
        navigate(
          `/servers/${op.target_id}/settings?tab=lifecycle&action=change-version${branchParam}`,
        );
      }
    } else if (op.type === "MODPACK_INSTALL") {
      navigate(
        `/servers/${op.target_id}/mods${opBranch ? `?branch=${encodeURIComponent(opBranch)}` : ""}`,
      );
    }
  }

  const doStartMain = useCallback((lastCommit = false) => {
    startMutation.mutate(lastCommit ? { serverId: serverId!, lastCommit: true } : serverId!, {
      onError: (err) => {
        if (isLiveSyncConflictError(err)) {
          setConflictWasRestart(false);
          setConflictOpen(true);
          return;
        }
        toast("error", "Server start failed", err.message);
        void queryClient.invalidateQueries({
          queryKey: queryKeys.console.history(serverId!),
        });
      },
    });
  }, [queryClient, serverId, startMutation]);

  const doRestartMain = useCallback((lastCommit = false) => {
    restartMutation.mutate(lastCommit ? { serverId: serverId!, lastCommit: true } : serverId!, {
      onError: (err) => {
        if (isLiveSyncConflictError(err)) {
          setConflictWasRestart(true);
          setConflictOpen(true);
          return;
        }
        toast(
          "error",
          "Server restart failed",
          err instanceof Error ? err.message : "Restart failed.",
        );
      },
    });
  }, [restartMutation, serverId]);

  function runPower(kind: "start" | "restart", lastCommit = false) {
    if (isNonMainBranch) {
      if (kind === "start") {
        branchStartMutation.mutate({
          ...branchTarget,
          template: branchRuntime?.container_provisioned ? undefined : selectedDataTemplateId,
        });
      } else branchRestartMutation.mutate(branchTarget);
    } else if (kind === "start") doStartMain(lastCommit);
    else doRestartMain(lastCommit);
  }

  async function requestPower(kind: "start" | "restart") {
    if (pendingPowerBusy) return;
    if (dirty) {
      setPendingPowerKind(kind);
      return;
    }
    if (gitBacked && (isNonMainBranch || !mainIsProtected)) {
      setPendingPowerBusy(true);
      const scan = await changesQuery.refetch();
      setPendingPowerBusy(false);
      if (scan.isError || scan.data?.changes?.length) {
        setPendingPowerKind(kind);
        return;
      }
    }
    runPower(kind);
  }

  async function confirmPower(commit: boolean) {
    if (!pendingPowerKind || !serverId || isServerLocked || isTransitioning) return;
    setPendingPowerBusy(true);
    try {
      if (commit) {
        await api.createServerCommit(serverId, {
          message: `Commit changes on ${selectedBranch}`, branch_name: selectedBranch,
        });
        await Promise.all([
          queryKeys.versioning.branches(serverId), queryKeys.versioning.commits(serverId),
          queryKeys.versioning.liveChanges(serverId, selectedBranch),
          queryKeys.plugins.list(serverId, selectedBranch),
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })));
      }
      setPendingPowerKind(null);
      runPower(pendingPowerKind, !commit);
    } catch (err) {
      toast("error", "Commit failed", err instanceof Error ? err.message : "Could not commit changes.");
    } finally {
      setPendingPowerBusy(false);
    }
  }

  return (
    <div className="min-h-screen bg-surface-page text-text-primary transition-colors flex flex-col">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:inset-block-start-3 focus:inset-inline-start-3 focus:z-50 focus:rounded-lg focus:bg-surface-elevated focus:px-4 focus:py-2 focus:text-sm focus:font-medium focus:text-accent-primary focus:shadow-lg focus:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
        onClick={() => {
          const main = document.getElementById("main-content");
          if (main) main.focus();
        }}
      >
        Skip to content
      </a>
      <LoadingBar />
      <TopBar />

      {/* Shared Unified Sidebar */}
      <Sidebar
        serverContext={{
          serverId: serverId!,
          serverName: resolvedServerName ?? undefined,
          serverType: effectiveServerType,
          supportsMods,
          supportsPlugins,
          canConsoleView,
          canFiles: canFilesNav,
          canSettings: canSettingsNav,
          canPluginsView,
          canExposureView,
          canBackupsView,
          canVersioningView,
          mode: serverMode,
          branch: isNonMainBranch ? selectedBranch : undefined,
        }}
      />

      <main
        id="main-content"
        tabIndex={-1}
        className={`min-h-[calc(100vh-3.5rem)] pt-14 overflow-y-auto pb-12 transition-all duration-200 outline-hidden flex flex-col flex-1 min-h-0 min-w-0 ${
          sidebarOpen ? "lg:pl-56" : "lg:pl-0"
        } ${currentSection === "Console" ? "lg:h-dvh lg:flex-none lg:pb-0 lg:after:h-24 lg:after:shrink-0" : ""}`}
      >
        <div className={`@container mx-auto w-full max-w-[1880px] p-4 sm:p-6 lg:px-8 space-y-3.5 pb-16 flex flex-col flex-1 min-h-0 ${currentSection === "Console" ? "lg:h-full lg:flex-none lg:pb-3" : "lg:py-6"}`}>
          {/* Breadcrumb Navigation */}
          <nav aria-label="Breadcrumb" className="flex items-center gap-2 text-xs flex-wrap text-text-muted">
            <Link
              to={currentSection === "Console" ? "/servers" : withBranch(`/servers/${serverId}/console`)}
              className="text-text-muted hover:text-text-primary flex items-center gap-1 transition-colors"
            >
              <Icon name="chevron-left" size={14} />
              <span>{resolvedServerName || "Server"}</span>
            </Link>
            <span className="text-border-subtle">/</span>

            {currentSection === "Files" && (filePathParts.length > 0 || fileName) ? (
              <>
                <Link
                  to={buildFilesPathUrl()}
                  className="text-text-muted hover:text-text-primary transition-colors"
                >
                  Files
                </Link>
                {filePathParts.map((part, index) => {
                  const pathUpTo = filePathParts.slice(0, index + 1).join("/");
                  const isLast = index === filePathParts.length - 1 && !fileName;
                  return (
                    <span key={pathUpTo} className="flex items-center gap-2">
                      <span className="text-border-subtle">/</span>
                      {isLast ? (
                        <span className="font-semibold text-text-primary">
                          {part}
                        </span>
                      ) : (
                        <Link
                          to={buildFilesPathUrl(pathUpTo)}
                          className="text-text-muted hover:text-text-primary transition-colors"
                        >
                          {part}
                        </Link>
                      )}
                    </span>
                  );
                })}
                {fileName && (
                  <span className="flex items-center gap-2">
                    <span className="text-border-subtle">/</span>
                    <span className="font-semibold text-text-primary">
                      {fileName}
                    </span>
                  </span>
                )}
              </>
            ) : (
              <span className="font-semibold text-text-primary">
                {currentSection}
              </span>
            )}
          </nav>

          {/* Keep the Console header in normal flow so it never covers log controls. */}
          <div
            data-testid="server-context-header"
            className={`${currentSection === "Console" ? "" : "min-[960px]:[@media(min-height:42rem)]:sticky top-14"} z-20 flex flex-col gap-3 rounded-xl border px-4 py-3 backdrop-blur-sm transition-colors ${
              isRunning
                ? "border-status-success-border/50 bg-surface-card/95 shadow-xs"
                : isStarting
                  ? "border-status-warning-border/50 bg-surface-card/95 shadow-xs"
                  : "border-border-subtle bg-surface-card/95 shadow-2xs"
            }`}
          >
            <div
              data-testid="server-header-primary-row"
              className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3"
            >
              {/* Left: Identity & Metadata */}
              <div className="flex items-center gap-3 min-w-0 max-w-full">
                <ServerIcon
                  serverId={effectiveServerId}
                  serverName={serverName}
                  serverType={effectiveServerType}
                  status={activeStatus}
                  iconDataUrl={server?.icon_data_url ?? null}
                  size={44}
                  className={
                    isRunning
                      ? "rounded-xl ring-2 ring-status-success/25 ring-offset-2 ring-offset-surface-card"
                      : ""
                  }
                />

                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    {/* Quick Server-Switcher Dropdown (strips ?branch= when changing server) */}
                    {isResolvingServerName ? (
                      <span
                        data-testid="server-name-skeleton"
                        aria-label="Loading server"
                        className="inline-block h-6 w-36 rounded-md bg-surface-muted animate-pulse"
                      />
                    ) : availableServers.length > 1 ? (
                      <ServerSwitcher
                        key={effectiveServerId}
                        serverId={effectiveServerId}
                        serverName={serverName}
                        servers={availableServers}
                        currentSubPath={currentSubPath}
                        search={location.search}
                      />
                    ) : (
                      <h1 className="truncate text-lg sm:text-xl font-bold tracking-tight text-text-primary">
                        {serverName}
                      </h1>
                    )}

                    {gitBacked && (
                      <div
                        className="relative max-w-full inline-flex items-center gap-1.5"
                        data-testid="branch-selector"
                      >
                        <Icon name="version-branch" size={12} className="text-text-muted" />
                        <span className="text-[11px] font-semibold uppercase tracking-wider text-text-muted">
                      {isNonMainBranch ? "Sandbox" : "Production"}
                        </span>
                        <select
                          aria-label="Switch branch"
                          data-testid="branch-switcher-select"
                          value={selectedBranch}
                        onChange={(event) => {
                          const to = event.target.value;
                          if (branchDraft) setPendingBranch({ from: location.key, to });
                          else selectBranch(to);
                        }}
                          className="min-w-0 max-w-44 appearance-none bg-surface-muted hover:bg-surface-hover text-text-secondary hover:text-text-primary text-xs font-medium py-1 pl-2.5 pr-7 rounded-lg border border-border-subtle hover:border-border-hover cursor-pointer transition-colors focus:outline-hidden focus-visible:ring-1 focus-visible:ring-border-focus"
                        >
                          {branches.map((branch) => (
                            <option
                              key={branch.name}
                              value={branch.name}
                              className="bg-surface-muted text-text-primary"
                            >
                              {branch.name}
                            </option>
                          ))}
                        </select>
                        <span className="pointer-events-none absolute right-2 text-text-muted">
                          <Icon name="chevron-down" size={12} />
                        </span>
                        {!isNonMainBranch && !dirty && mainHasUnapplied && !mainIsProtected && (
                          <span
                            data-testid="main-pending-dot"
                            title="Unapplied or uncommitted changes on main"
                            className="h-2 w-2 rounded-full bg-status-warning shrink-0"
                          />
                        )}
                      </div>
                    )}

                    <StatusBadge status={activeStatus} />
                    {isNonMainBranch && branchRuntime && !branchRuntime.container_provisioned && (
                      <span
                        data-testid="branch-unprovisioned-badge"
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium bg-surface-muted text-text-muted border border-border-subtle"
                      >
                        No Container
                      </span>
                    )}
                    {server?.server_type && <LoaderBadge loader={server.server_type} />}
                    {server?.provider && (
                      <span
                        data-testid="server-provider-badge"
                        className={
                          "inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium " +
                          (server.provider === "docker"
                            ? "bg-status-info-bg text-status-info"
                            : "bg-surface-muted text-text-secondary")
                        }
                        title={
                          server.provider === "docker"
                            ? "Running in a Docker Container"
                            : "Running directly on Host Filesystem / Process"
                        }
                      >
                        <Icon name={server.provider === "docker" ? "server" : "folder"} size={12} />
                        {server.provider === "docker" ? "Container" : "File / Host"}
                      </span>
                    )}
                  </div>

                  {server && (
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-text-muted">
                      <span className="font-mono">
                        <strong className="text-text-secondary">MC:</strong> {server.minecraft_version}
                      </span>
                      {serverAddress && currentSubPath !== "network" && (
                        <>
                          <span className="text-border-subtle">•</span>
                          <button
                            type="button"
                            data-testid="server-header-copy-address"
                            onClick={handleCopyAddress}
                            aria-label={copiedAddress ? "Join address copied" : `Copy join address ${serverAddress}`}
                            className="inline-flex items-center gap-1 rounded-md cursor-pointer focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
                            title={
                              isHeaderAddressPublic
                                ? "Public exposure address — click to copy"
                                : "Join address — click to copy"
                            }
                          >
                            {isHeaderAddressPublic && (
                              <Icon name="globe" size={12} className="text-status-success" />
                            )}
                            <strong className="text-text-secondary">Address:</strong>
                            <Chip
                              label={copiedAddress ? "Copied!" : serverAddress}
                              size="xs"
                              variant="inset"
                              className="font-mono text-[11px]"
                            />
                          </button>
                        </>
                      )}
                    </div>
                  )}
                </div>
              </div>

              {/* Far-Right: Active Operation Pill & Power Lifecycle Button Group */}
              <div className="flex items-center gap-2 shrink-0 flex-wrap">
                {activeLifecycleOp && activeLockLabel && (
                  <button
                    type="button"
                    data-testid="server-active-op-pill"
                    onClick={() => openDetails(activeLifecycleOp.id)}
                    title="View active operation progress"
                    className="inline-flex items-center gap-1.5 rounded-lg border border-accent-primary/40 bg-accent-primary/10 px-2.5 py-1.5 text-xs font-semibold text-accent-primary hover:bg-accent-primary/15 transition-colors cursor-pointer"
                  >
                    <span className="h-2 w-2 rounded-full bg-accent-primary animate-pulse" />
                    <span>{activeLockLabel}</span>
                  </button>
                )}

                {canPowerServer && (
                  <div
                    ref={powerRef}
                    onKeyDown={(event) => { if (event.key === "Escape") setPendingPowerKind(null); }}
                    data-testid="server-header-power-actions"
                    className="relative flex items-center gap-2 shrink-0"
                  >
                    {dirty && (isRunning || !canStop) && (
                      <button type="button" data-testid="main-pending-dot" aria-expanded={Boolean(pendingPowerKind)}
                        disabled={pendingPowerBusy || isServerLocked || isTransitioning}
                        className="inline-flex items-center gap-1.5 rounded-full bg-surface-muted px-2 py-1 text-xs text-text-secondary hover:bg-surface-hover"
                        onClick={() => setPendingPowerKind(pendingPowerKind ? null : isRunning ? "restart" : "start")}>
                        <span className="size-1.5 rounded-full bg-status-warning" />Uncommitted changes
                      </button>
                    )}
                    {canStop ? (
                      <>
                        {isRunning && (
                          <Button
                            size="sm"
                            variant="secondary"
                            icon="restart"
                            disabled={isTransitioning || isServerLocked}
                            title={
                              isServerLocked && activeLockLabel
                                ? `Locked while ${activeLockLabel.toLowerCase()}`
                                : undefined
                            }
                            onClick={() => void requestPower("restart")}
                          >
                            Restart
                          </Button>
                        )}
                        <InlineConfirmButton
                          size="sm"
                          variant="danger"
                          icon="stop"
                          label="Stop"
                          confirmLabel="Sure?"
                          disabled={
                            isStopping ||
                            isServerLocked ||
                            (isNonMainBranch
                              ? branchStopMutation.isPending
                              : stopMutation.isPending)
                          }
                          title={
                            isServerLocked && activeLockLabel
                              ? `Locked while ${activeLockLabel.toLowerCase()}`
                              : isNonMainBranch
                                ? `Stop branch ${selectedBranch}`
                                : "Stop server"
                          }
                          onConfirm={() => {
                            if (isNonMainBranch) {
                              branchStopMutation.mutate(branchTarget);
                            } else {
                              stopMutation.mutate(serverId!);
                            }
                          }}
                        />
                      </>
                    ) : (
                      <Button
                        size="sm"
                        variant="primary"
                        icon="play"
                        disabled={isTransitioning || isServerLocked || !server}
                        title={
                          isServerLocked && activeLockLabel
                            ? `Locked while ${activeLockLabel.toLowerCase()}`
                            : undefined
                        }
                        onClick={() => void requestPower("start")}
                      >
                        Start
                      </Button>
                    )}
                    {pendingPowerKind && (
                      <div data-testid="main-pending-popover" role="dialog" aria-label="Uncommitted changes"
                        className="absolute right-0 top-full z-40 mt-2 w-64 space-y-1 rounded-xl border border-border-default bg-surface-card p-2 shadow-lg">
                        <p className="truncate px-2 py-1 text-xs text-text-secondary">{changesQuery.isError ? "Could not check changes" : "Uncommitted changes"} · {selectedBranch}</p>
                        <button type="button" disabled={pendingPowerBusy || isTransitioning || isServerLocked}
                          onClick={() => void confirmPower(true)} className="w-full rounded-lg bg-accent-primary px-3 py-2 text-sm font-medium text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50">
                          {pendingPowerKind === "restart" ? "Commit & Restart" : "Commit & Start"}
                        </button>
                        <button type="button" disabled={pendingPowerBusy || isTransitioning || isServerLocked}
                          onClick={() => void confirmPower(false)} className="w-full rounded-lg px-3 py-2 text-sm text-text-primary hover:bg-surface-hover disabled:opacity-50">
                          {pendingPowerKind === "restart" ? "Restart Anyway" : "Start on Last Commit"}
                        </button>
                        <p className="px-2 pb-1 text-xs text-text-muted">Use the last commit and keep your edits.</p>
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>

            {/* Sub-Page Navigation Pills (Mobile/Tablet only) */}
            <div className="w-full pt-2.5 border-t border-border-subtle flex items-center justify-between flex-wrap gap-2 lg:hidden">
              <nav aria-label="Server quick navigation" className="flex items-center gap-1.5 overflow-x-auto py-0.5 text-xs">
                {navPills.map((pill) => {
                  const isActive =
                    pill.id === "console"
                      ? currentSubPath === "console"
                      : currentSubPath === pill.id || currentSubPath.startsWith(`${pill.id}/`);
                  return (
                    <Link
                      key={pill.id}
                      to={pill.path}
                      aria-label={`Quick ${pill.label}`}
                      className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium transition-colors ${
                        isActive
                          ? "bg-accent-primary text-accent-contrast-text shadow-xs font-semibold"
                          : "bg-surface-muted text-text-secondary hover:bg-surface-hover hover:text-text-primary border border-border-subtle hover:border-border-hover"
                      }`}
                    >
                      <Icon name={pill.icon} size={13} />
                      <span>{pill.label}</span>
                    </Link>
                  );
                })}
              </nav>
            </div>
          </div>

          {/* Pending Settings Restart Notice Banner */}
          {hasPendingSettings && (
            <div
              data-testid="pending-settings-banner"
              role="status"
              className="notice-warning flex flex-wrap items-center justify-between gap-3"
            >
              <div className="flex items-center gap-2 text-text-primary">
                <Icon name="alert" size={15} className="text-status-warning shrink-0" />
                <span>
                  Settings changes pending restart.
                </span>
              </div>
              <div className="flex items-center gap-2">
                <Link
                  to={`/servers/${effectiveServerId}/settings`}
                  className="px-2.5 py-1 rounded-lg border border-border-default bg-surface-card text-text-primary font-medium hover:bg-surface-hover transition-colors"
                >
                  View Settings
                </Link>
                {canPowerServer && isRunning && (
                  <button
                    type="button"
                    data-testid="pending-settings-restart-btn"
                    disabled={isTransitioning || isServerLocked}
                    onClick={() => void requestPower("restart")}
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-accent-primary text-accent-contrast-text font-semibold hover:bg-accent-hover disabled:opacity-50 transition-colors cursor-pointer"
                  >
                    <Icon name="restart" size={12} />
                    <span>Restart</span>
                  </button>
                )}
              </div>
            </div>
          )}

          <ServerBranchContext.Provider value={branchContextValue}>
            <UpgradePinnedBanner key={effectiveServerId} serverId={effectiveServerId} onOpenChangeVersion={() => setChangeVersionOpen(true)} />
            {serverMode === "advanced" &&
              (isNonMainBranch || currentSection === "Console" || currentSection === "Plugins" || currentSection === "Mods") && (
                <LiveSyncBanner
                  key={selectedBranch}
                  serverId={effectiveServerId}
                  serverRunning={isRunning || (isNonMainBranch && isStarting)}
                  branchHead={branches.find((branch) => branch.name === selectedBranch)?.head_commit_id}
                  activeCommit={branchRuntime?.active_commit_sha}
                  onRestart={canPowerServer ? () => void requestPower("restart") : undefined}
                  restartDisabled={isTransitioning || isServerLocked || pendingPowerBusy}
                />
              )}

            <ErrorBoundary>
              <Suspense fallback={<RouteFallback />}>
                <Outlet />
              </Suspense>
            </ErrorBoundary>
            {changeVersionOpen && server && (
              <SafeUpgradeWizardModal
                key={`${effectiveServerId}-${selectedBranch}-shell-wizard`}
                serverId={effectiveServerId}
                serverName={server.name}
                isOpen
                onClose={() => setChangeVersionOpen(false)}
                serverMode={serverMode}
                serverType={server.server_type}
                currentMc={server.minecraft_version}
              />
            )}
          </ServerBranchContext.Provider>

          <ConfirmDialog
            open={Boolean(branchDraft && pendingBranch?.from === location.key)}
            title="Discard unsaved changes?"
            description={`Discard edits to ${branchDraft} on ${selectedBranch} and switch to ${pendingBranch?.to}?`}
            confirmLabel="Discard and switch"
            cancelLabel="Keep editing"
            variant="warning"
            onCancel={() => setPendingBranch(null)}
            onConfirm={() => {
              if (pendingBranch?.from === location.key) selectBranch(pendingBranch.to);
              setPendingBranch(null);
            }}
          />
        </div>
      </main>

      {activeDetailsId && (
        <OperationDetailsModal
          operationId={activeDetailsId}
          onClose={closeDetails}
          onRetry={canWriteServer ? handleRetryOperation : undefined}
        />
      )}
      {serverId && conflictOpen && (
        <ConflictResolutionModal
          serverId={serverId}
          serverRunning={conflictWasRestart}
          onClose={() => setConflictOpen(false)}
        />
      )}
      <Toaster />
    </div>
  );
}
