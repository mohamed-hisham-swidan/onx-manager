import { useState, useEffect, useMemo, useContext, useRef } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  QueryClient,
  QueryClientContext,
  QueryClientProvider,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { Icon } from "@/components/ui/Icon";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useOperationStore } from "@/operations/stores/operationStore";
import type { OperationDetail } from "@/operations/types";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import type { EditSelection } from "@/server_manager/types/editPreview";
import { ConflictResolutionModal } from "@/server_manager/components/versioning/ConflictResolutionModal";
import { isLiveSyncConflictError } from "@/server_manager/utils/liveSync";
import {
  invalidateVersioningScope,
  useBranchRuntimeQuery,
  useGitHubStatusQuery,
  useVersioningBranches,
  useVersioningCommits,
  useVersioningDataTemplates,
  useVersioningLiveChanges,
  useVersioningMutations,
  useVersioningRefreshState,
  useVersioningSettings,
  useVersioningTags,
} from "@/server_manager/hooks/useVersioning";
import { BranchCockpitTab } from "@/server_manager/components/versioning/BranchCockpitTab";
import { CommitTimeline } from "@/server_manager/components/versioning/CommitTimeline";
import { SyncAndVaultTab } from "@/server_manager/components/versioning/SyncAndVaultTab";
import { type GitHubSyncAlertState } from "@/server_manager/components/versioning/GitHubSyncPanel";
import { BranchProtectionModal } from "@/server_manager/components/BranchProtectionModal";
import { CreateTagModal } from "@/server_manager/components/CreateTagModal";
import { CommitDiffModal } from "@/server_manager/components/CommitDiffModal";
import {
  ConnectGitHubModal,
  DisconnectGitHubModal,
  GitHubWebhookDeliveriesModal,
  RotateGitHubCredentialsModal,
} from "@/server_manager/components/versioning/GitHubModals";
import {
  BranchConsoleActivityModal,
  BranchPortSetModal,
  DataTemplatesModal,
  StartBranchRunModal,
  StopBranchRunModal,
} from "@/server_manager/components/versioning/BranchRunModals";
import {
  CreateBranchModal,
  type CreateBranchSourceCommit,
  CreateCommitModal,
  DeployLiveModal,
  MergeBranchModal,
} from "@/server_manager/components/versioning/VersioningModals";
import type {
  PortSet,
  ServerBranch,
  ServerCommit,
} from "@/server_manager/types";

type VersioningTab = "branches" | "snapshots" | "sync";

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function classifyGitHubSyncError(
  err: unknown,
  fallback: string,
): GitHubSyncAlertState {
  const rec = isPlainObject(err) ? err : null;
  const detail = isPlainObject(rec?.detail) ? rec.detail : null;
  const code =
    typeof rec?.code === "string"
      ? rec.code
      : typeof detail?.code === "string"
        ? detail.code
        : null;
  const detailMessage =
    detail && typeof detail.message === "string" ? detail.message : null;
  const message =
    err instanceof Error && err.message
      ? err.message
      : detailMessage ?? fallback;

  if (code === "GITHUB_AUTH_FAILED" || detail?.needs_reauth === true) {
    return { kind: "auth_failed", code, message };
  }
  if (code === "GITHUB_NON_FAST_FORWARD_MAIN") {
    return {
      kind: "non_fast_forward_main",
      code,
      message,
      localSha: typeof detail?.local_sha === "string" ? detail.local_sha : null,
      remoteSha:
        typeof detail?.remote_sha === "string" ? detail.remote_sha : null,
    };
  }
  if (code === "GITHUB_PUSH_REJECTED") {
    const forbiddenPaths = Array.isArray(detail?.forbidden_paths)
      ? detail.forbidden_paths.filter((p): p is string => typeof p === "string")
      : [];
    return {
      kind: "push_rejected",
      code,
      message,
      branch: typeof detail?.branch === "string" ? detail.branch : null,
      reason: typeof detail?.reason === "string" ? detail.reason : null,
      forbiddenPaths,
    };
  }
  return { kind: "generic", code, message };
}

function normalizeTab(raw: string | null): VersioningTab {
  if (raw === "snapshots" || raw === "sync" || raw === "branches") {
    return raw;
  }
  return "branches";
}

function ServerVersioningPageInner() {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const { serverId = "" } = useParams<{ serverId: string }>();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const branchCtx = useServerBranchContext();
  const { canVersioning } = useAuthPermissions();
  const canEdit = canVersioning(serverId);

  const activeTab =
    searchParams.get("openVault") === "true"
      ? "sync"
      : normalizeTab(searchParams.get("tab"));
  const setActiveTab = (tab: VersioningTab) => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("tab", tab);
        return next;
      },
      { replace: true },
    );
  };

  // Selected branch synced with ServerBranchContext
  const [localBranch, setLocalBranch] = useState<string>(
    branchCtx?.branch || "main",
  );
  const candidateBranch = branchCtx?.branch || localBranch;
  const selectBranch = (name: string) => {
    setLocalBranch(name);
    branchCtx?.setBranch(name);
  };

  // Server detail query (branch-scoped so version/loader reflect active branch)
  const serverBranchParam =
    candidateBranch && candidateBranch !== "main" ? candidateBranch : undefined;
  const serverQuery = useQuery({
    queryKey: queryKeys.servers.detail(serverId, serverBranchParam),
    queryFn: () =>
      typeof api.getServer === "function"
        ? api.getServer(serverId, serverBranchParam)
        : Promise.resolve(null),
    enabled: Boolean(serverId),
  });
  const serverDetail = serverQuery.data ?? null;
  const resolvedMode = branchCtx?.serverMode ?? serverDetail?.mode;
  const isSimpleMode = resolvedMode === "simple";
  const queriesEnabled = Boolean(serverId) && !isSimpleMode;

  // React Query data hooks
  const branchesQuery = useVersioningBranches(serverId, queriesEnabled);
  const branches = useMemo(
    () => (Array.isArray(branchesQuery.data) ? branchesQuery.data : []),
    [branchesQuery.data],
  );
  const selectedBranch =
    branches.length > 0 && !branches.some((b) => b.name === candidateBranch)
      ? (branches.find((b) => b.name === "main")?.name ?? branches[0].name)
      : candidateBranch;

  useEffect(() => {
    if (
      branchesQuery.isSuccess &&
      branches.length > 0 &&
      branchCtx &&
      branchCtx.branch !== "main" &&
      !branches.some((b) => b.name === branchCtx.branch)
    ) {
      const fallback = branches.find((b) => b.name === "main")?.name ?? branches[0].name;
      branchCtx.setBranch(fallback);
    }
  }, [branchesQuery.isSuccess, branches, branchCtx]);

  const commitsQuery = useVersioningCommits(
    serverId,
    selectedBranch,
    queriesEnabled,
  );
  const tagsQuery = useVersioningTags(serverId, queriesEnabled);
  const refreshStateQuery = useVersioningRefreshState(serverId, queriesEnabled);
  const settingsQuery = useVersioningSettings(serverId, queriesEnabled);
  const liveChangesQuery = useVersioningLiveChanges(
    serverId,
    selectedBranch,
    queriesEnabled,
  );
  const dataTemplatesQuery = useVersioningDataTemplates(
    serverId,
    queriesEnabled,
  );
  const branchRuntimeQuery = useBranchRuntimeQuery(
    serverId,
    selectedBranch,
    queriesEnabled && selectedBranch !== "main",
  );
  const githubStatusQuery = useGitHubStatusQuery(serverId, queriesEnabled);

  const commits = useMemo(
    () => (Array.isArray(commitsQuery.data) ? commitsQuery.data : []),
    [commitsQuery.data],
  );
  const tags = useMemo(
    () => (Array.isArray(tagsQuery.data) ? tagsQuery.data : []),
    [tagsQuery.data],
  );
  const refreshState = refreshStateQuery.data ?? null;
  const settings = settingsQuery.data ?? null;
  const liveChanges = liveChangesQuery.data ?? null;
  const dataTemplates = useMemo(
    () =>
      Array.isArray(dataTemplatesQuery.data) ? dataTemplatesQuery.data : [],
    [dataTemplatesQuery.data],
  );
  const branchRuntime = branchRuntimeQuery.data ?? null;
  const githubStatus = githubStatusQuery.data ?? null;

  const mutations = useVersioningMutations(serverId);

  // Page feedback banners
  const [error, setError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(null);

  // Deep-link support for ?openVault=true: land on the Sync & Vault tab.
  const openVaultParam = searchParams.get("openVault");
  const vaultScrollDoneRef = useRef(false);
  useEffect(() => {
    if (openVaultParam !== "true" || activeTab !== "sync") return;
    if (!vaultScrollDoneRef.current) {
      vaultScrollDoneRef.current = true;
      const raf = requestAnimationFrame(() => {
        document
          .getElementById("vault-section")
          ?.scrollIntoView?.({ behavior: "smooth", block: "start" });
      });
      return () => cancelAnimationFrame(raf);
    }
  }, [openVaultParam, activeTab]);
  useEffect(() => {
    if (openVaultParam !== "true") return;
    setSearchParams(
      (prev) => {
        if (!prev.has("openVault")) return prev;
        const next = new URLSearchParams(prev);
        next.delete("openVault");
        next.set("tab", "sync");
        return next;
      },
      { replace: true },
    );
  }, [openVaultParam, setSearchParams]);

  // Modal & action state
  const [isNewBranchOpen, setIsNewBranchOpen] = useState(false);
  const [newBranchName, setNewBranchName] = useState("");
  const [newBranchSourceCommit, setNewBranchSourceCommit] =
    useState<CreateBranchSourceCommit | null>(null);

  const [snapshotBranch, setSnapshotBranch] = useState<string | null>(null);
  const [newCommitMessage, setNewCommitMessage] = useState("");
  const [commitForceBypass, setCommitForceBypass] = useState(false);
  const [commitForceReason, setCommitForceReason] = useState("");

  const [deployModalTarget, setDeployModalTarget] = useState<{
    open: boolean;
    commit: ServerCommit | null;
  }>({ open: false, commit: null });
  const [deployBootCheck, setDeployBootCheck] = useState(false);
  const [serverStoppedConfirmed, setServerStoppedConfirmed] = useState(false);
  const [liveConflictOpen, setLiveConflictOpen] = useState(false);
  const [liveConflictWasRestart, setLiveConflictWasRestart] = useState(false);
  const serverDetailStatus = (serverDetail?.status ?? "").toLowerCase();
  const resolveRequested = searchParams.get("resolve") === "true" && !!serverDetail;
  const closeLiveConflict = () => {
    setLiveConflictOpen(false);
    if (resolveRequested) {
      const next = new URLSearchParams(searchParams);
      next.delete("resolve");
      setSearchParams(next, { replace: true });
    }
  };
  const [prevServerDetailStatus, setPrevServerDetailStatus] =
    useState(serverDetailStatus);
  if (serverDetailStatus !== prevServerDetailStatus) {
    setPrevServerDetailStatus(serverDetailStatus);
    if (["running", "starting", "online"].includes(serverDetailStatus)) {
      setServerStoppedConfirmed(false);
    }
  }

  const [showRollbackConfirm, setShowRollbackConfirm] = useState(false);
  const [runRollbackHealthGate, setRunRollbackHealthGate] = useState(false);

  // Tracked live-refresh / rollback operation being watched (one-shot per id).
  const [trackedOp, setTrackedOp] = useState<{
    id: string;
    kind: "restore" | "rollback";
    label: string;
    runHealthGate?: boolean;
  } | null>(null);
  const navigatedOpRef = useRef<string | null>(null);
  const settledOpRef = useRef<string | null>(null);
  const startAfterApplyRef = useRef(false);

  const [mergeSourceBranch, setMergeSourceBranch] = useState<string | null>(
    null,
  );
  const [isMergeBranchOpen, setIsMergeBranchOpen] = useState(false);

  const [protectionModalBranch, setProtectionModalBranch] =
    useState<ServerBranch | null>(null);
  const [archiveConfirmBranch, setArchiveConfirmBranch] =
    useState<ServerBranch | null>(null);
  const [deleteConfirmBranch, setDeleteConfirmBranch] =
    useState<ServerBranch | null>(null);
  const [forceDeleteConfirm, setForceDeleteConfirm] = useState<{
    branch: ServerBranch;
    unmergedCount: number | null;
    message: string;
  } | null>(null);

  const [tagModalCommitId, setTagModalCommitId] = useState<string | null>(null);
  const [diffParams, setDiffParams] = useState<{
    from: string;
    to: string;
    parentIds?: string[];
  } | null>(null);

  // Branch Sandbox modal state
  const [sandboxTargetBranch, setSandboxTargetBranch] = useState<string | null>(
    null,
  );
  const [startSandboxModal, setStartSandboxModal] = useState<{
    open: boolean;
    branchName: string;
    commitSha?: string | null;
  }>({ open: false, branchName: "", commitSha: null });
  const [stopSandboxModal, setStopSandboxModal] = useState<{
    open: boolean;
    branchName: string;
    runtimeId?: string | null;
  }>({ open: false, branchName: "", runtimeId: null });
  const [portSetModal, setPortSetModal] = useState<{
    open: boolean;
    branchName: string;
    portSet: PortSet | null;
  }>({ open: false, branchName: "", portSet: null });
  const [destroyConfirmBranch, setDestroyConfirmBranch] = useState<
    string | null
  >(null);
  const [dataTemplatesModalMode, setDataTemplatesModalMode] = useState<
    "closed" | "list" | "save-branch"
  >("closed");
  const [saveTemplateRuntimeId, setSaveTemplateRuntimeId] = useState<
    string | null
  >(null);
  const [branchConsoleModal, setBranchConsoleModal] = useState<{
    branchName: string;
    tab: "console" | "activity";
  } | null>(null);
  const [uncommittedWarning, setUncommittedWarning] = useState<{
    branchName: string;
    commitSha: string;
  } | null>(null);

  // GitHub Sync modals & transient state
  const [isGitHubFetching, setIsGitHubFetching] = useState(false);
  const [isGitHubPushing, setIsGitHubPushing] = useState(false);
  const [githubSyncAlert, setGithubSyncAlert] =
    useState<GitHubSyncAlertState | null>(null);
  const [isConnectGitHubOpen, setIsConnectGitHubOpen] = useState(false);
  const [isRotateGitHubOpen, setIsRotateGitHubOpen] = useState(false);
  const [isDisconnectGitHubOpen, setIsDisconnectGitHubOpen] = useState(false);
  const [isWebhookDeliveriesOpen, setIsWebhookDeliveriesOpen] = useState(false);

  const mainBranchObj = branches.find((b) => b.name === "main") ?? null;
  const snapshotBranchObj =
    branches.find((b) => b.name === (snapshotBranch ?? selectedBranch)) ?? null;
  const isDirectCommitBlocked = Boolean(
    snapshotBranchObj?.is_protected &&
      snapshotBranchObj.protection_policy &&
      !snapshotBranchObj.protection_policy.allow_direct_commit,
  );
  const allowForceBypass = Boolean(
    snapshotBranchObj?.protection_policy?.allow_force_bypass,
  );

  const latestJournal = refreshState?.latest_journal ?? null;
  const liveCommitSha = refreshState?.live_commit_sha ?? null;
  const mainHeadSha = mainBranchObj?.head_commit_id ?? null;
  const selectedBranchObj =
    branches.find((b) => b.name === selectedBranch) ?? null;
  const selectedBranchWritable = Boolean(
    selectedBranchObj &&
      selectedBranchObj.is_protected !== true &&
      selectedBranchObj.status !== "archived",
  );
  const canConfirmUpgrade = Boolean(
    refreshState?.can_confirm_upgrade && latestJournal?.phase === "COMPLETED",
  );
  const canReleasePins = Boolean(
    latestJournal &&
      (latestJournal.phase === "ROLLED_BACK" ||
        latestJournal.phase === "FAILED_CLEAN") &&
      Boolean(latestJournal.class_c_snapshot_id),
  );

  useEffect(() => {
    if (!trackedOp) return;
    const { id: targetOpId, kind, label, runHealthGate } = trackedOp;
    const invalidate = () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.servers.all });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.servers.detail(serverId),
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.versioning.branches(serverId),
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.versioning.commits(serverId),
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.versioning.refresh(serverId),
      });
    };

    const handleOpUpdate = (op: OperationDetail | undefined) => {
      if (!op) return;
      const hgStep = op.steps?.find((step) => step.step_id === "HEALTH_GATE");
      const healthGateActive =
        op.current_step_id === "HEALTH_GATE" ||
        Boolean(
          hgStep &&
            (hgStep.status === "IN_PROGRESS" ||
              (hgStep.status as string) === "RUNNING"),
        );
      const allowAutoNav =
        runHealthGate !== false && op.metadata?.run_health_gate !== false;
      if (
        allowAutoNav &&
        healthGateActive &&
        op.status !== "FAILED" &&
        op.status !== "COMPLETED" &&
        navigatedOpRef.current !== op.id
      ) {
        navigatedOpRef.current = op.id;
        setLocalBranch("main");
        branchCtx?.setBranch("main");
        invalidate();
        navigate(`/servers/${serverId}/console`);
      }

      if (
        ["COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"].includes(op.status) &&
        settledOpRef.current !== op.id
      ) {
        settledOpRef.current = op.id;
        invalidate();
        if (op.status === "COMPLETED") {
          setActionSuccess(
            kind === "rollback"
              ? "Reverted live server to previous deployment."
              : `Restored live server to ${label}.`,
          );
        } else {
          const detail =
            op.error_message ||
            (op.status === "FAILED"
              ? "The operation failed and was automatically rolled back."
              : `Operation ${op.status.toLowerCase().replace("_", " ")}.`);
          setError(
            kind === "rollback"
              ? `Undo deploy failed: ${detail}`
              : `Restore to live failed: ${detail}`,
          );
        }
      }
    };

    const unsubscribe = useOperationStore.subscribe((state) => {
      handleOpUpdate(state.operations[targetOpId]);
    });
    const initialOp = useOperationStore.getState().operations[targetOpId];
    if (initialOp) {
      queueMicrotask(() => handleOpUpdate(initialOp));
    }
    return unsubscribe;
  }, [trackedOp, queryClient, serverId, navigate, branchCtx]);

  // Surface critical query load failures honestly
  const loadError =
    branchesQuery.error || commitsQuery.error || refreshStateQuery.error;
  const loadErrorMsg =
    loadError instanceof Error ? loadError.message : null;

  // Simple Mode Guard: zero versioning API calls fired!
  if (isSimpleMode) {
    return (
      <div className="max-w-4xl mx-auto p-4 sm:p-6">
        <div
          data-testid="versioning-simple-mode-guard"
          className="rounded-xl border border-border-default bg-surface-card p-6 sm:p-8 text-center space-y-4 shadow-xs"
        >
          <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-xl bg-accent-primary/10 text-accent-primary">
            <Icon name="version-branch" size={24} />
          </div>
          <div className="space-y-1.5">
            <h1 className="text-xl font-bold text-text-primary">
              Git &amp; Versioning Requires Advanced Mode
            </h1>
            <p className="text-sm text-text-muted max-w-lg mx-auto">
              This server is currently running in Simple Mode. Switch to Git-backed Advanced Mode in Server Settings to unlock branches, isolated test sandboxes, snapshots, and instant rollback.
            </p>
          </div>
          <div>
            <Link
              to={`/servers/${serverId}/settings?tab=lifecycle`}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-4 py-2 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover shadow-xs transition-colors"
            >
              <Icon name="settings" size={14} />
              Open Lifecycle Settings
            </Link>
          </div>
        </div>
      </div>
    );
  }

  const refreshAll = () => {
    void invalidateVersioningScope(queryClient, serverId, selectedBranch);
  };

  const handleCreateBranch = async () => {
    const trimmed = newBranchName.trim();
    if (!serverId || !trimmed || !canEdit) return;
    setError(null);
    const sourceCommit = newBranchSourceCommit;
    try {
      await mutations.createBranch.mutateAsync(
        sourceCommit
          ? { name: trimmed, from_commit: sourceCommit.sha }
          : { name: trimmed },
      );
      selectBranch(trimmed);
      setNewBranchName("");
      setNewBranchSourceCommit(null);
      setIsNewBranchOpen(false);
      void invalidateVersioningScope(queryClient, serverId, trimmed);
      setActionSuccess(
        sourceCommit
          ? `Branch '${trimmed}' created from commit ${sourceCommit.shortSha}.`
          : `Branch '${trimmed}' created.`,
      );
    } catch (err: unknown) {
      setError(
        err instanceof Error ? err.message : "Failed to create branch.",
      );
    }
  };

  const handleCreateCommit = async () => {
    const targetBranch = snapshotBranch ?? selectedBranch;
    if (!serverId || !newCommitMessage.trim() || !canEdit) return;
    setError(null);
    try {
      await mutations.createCommit.mutateAsync({
        message: newCommitMessage.trim(),
        branch_name: targetBranch,
        ...(commitForceBypass
          ? {
              force: true,
              force_reason: commitForceReason.trim() || undefined,
            }
          : {}),
      });
      setNewCommitMessage("");
      setCommitForceBypass(false);
      setCommitForceReason("");
      setSnapshotBranch(null);
      setActionSuccess(`Changes committed on '${targetBranch}'.`);
    } catch (err: unknown) {
      setError(
        err instanceof Error ? err.message : "Failed to commit changes.",
      );
    }
  };

  const handleDeployOrRestore = async (
    selection: EditSelection,
    targetCommitSha: string,
    runHealthGate: boolean,
    options?: { applyToLive: boolean; startAfterApply: boolean },
  ) => {
    if (!serverId || !canEdit) return;
    setError(null);
    setActionSuccess(null);
    const startAfterApply = startAfterApplyRef.current || options?.startAfterApply === true;
    startAfterApplyRef.current = false;
    const res = await mutations.refreshServer.mutateAsync({
      edit_selection: selection,
      background: true,
      run_health_gate: runHealthGate,
      ...(options && !options.applyToLive ? { apply_to_live: false } : {}),
      ...(startAfterApply ? { start_after_apply: true } : {}),
      target_main_sha: targetCommitSha,
    });
    const shortSha = targetCommitSha ? targetCommitSha.slice(0, 8) : "main";
    if (res?.operation_id) {
      setDeployModalTarget({ open: false, commit: null });
      setLiveConflictOpen(false);
      setTrackedOp({
        id: res.operation_id,
        kind: "restore",
        label: shortSha,
        runHealthGate,
      });
      return;
    }
    setDeployModalTarget({ open: false, commit: null });
    setLiveConflictOpen(false);
    const phase = res?.phase ?? null;
    if (
      res?.rolled_back ||
      (phase && phase !== "COMPLETED" && phase !== "UPGRADE_CONFIRMED")
    ) {
      setError(
        res?.error ||
          "Boot check failed, so the live server was automatically restored to the previous files.",
      );
      return;
    }
    setActionSuccess(
      targetCommitSha
        ? `Restored snapshot ${shortSha} to the live server.`
        : "Synced main to the live server.",
    );
  };

  const handleUnifiedRestart = async () => {
    if (!serverId || !canEdit) return;
    setError(null);
    setActionSuccess(null);
    try {
      await api.restartServer(serverId);
    } catch (err: unknown) {
      if (isLiveSyncConflictError(err)) {
        setLiveConflictWasRestart(true);
        setLiveConflictOpen(true);
        return;
      }
      setError(err instanceof Error ? err.message : "Restart failed.");
      return;
    }
    await queryClient.invalidateQueries({
      queryKey: queryKeys.servers.detail(serverId),
    });
    await queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.refresh(serverId),
    });
  };

  const handleRestoreConfirm = async (
    targetCommitSha: string,
    options: { restart: boolean; start: boolean },
  ) => {
    if (!serverId || !canEdit) return;
    setError(null);
    setActionSuccess(null);
    await mutations.refreshServer.mutateAsync({
      target_main_sha: targetCommitSha,
      apply_to_live: false,
    });
    setDeployModalTarget({ open: false, commit: null });
    const shortSha = targetCommitSha.slice(0, 8);
    if (options.restart) {
      try {
        await api.restartServer(serverId);
      } catch (err: unknown) {
        if (isLiveSyncConflictError(err)) {
          setLiveConflictWasRestart(true);
          setLiveConflictOpen(true);
          return;
        }
        throw err;
      }
      setActionSuccess(`Restored snapshot ${shortSha}. Restarted to sync it.`);
      return;
    }
    if (options.start) {
      try {
        await api.startServer(serverId);
      } catch (err: unknown) {
        if (isLiveSyncConflictError(err)) {
          setLiveConflictWasRestart(false);
          setLiveConflictOpen(true);
          return;
        }
        throw err;
      }
      setActionSuccess(`Restored snapshot ${shortSha}. Started to sync it.`);
      return;
    }
    setActionSuccess(`Restored snapshot ${shortSha} to main.`);
    await queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.refresh(serverId),
    });
    await queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.branches(serverId),
    });
  };

  const handleGitHubFetch = async () => {
    if (!serverId || !api.fetchGitHubSync || !canEdit) return;
    setIsGitHubFetching(true);
    setGithubSyncAlert(null);
    try {
      const res = await api.fetchGitHubSync(serverId);
      setActionSuccess(
        res.main_fast_forwarded
          ? "Fetched from GitHub and fast-forwarded 'main'."
          : "Fetched from GitHub.",
      );
      refreshAll();
    } catch (err: unknown) {
      const classified = classifyGitHubSyncError(
        err,
        "Failed to fetch from GitHub.",
      );
      setGithubSyncAlert(classified);
      if (
        classified.kind === "auth_failed" ||
        classified.kind === "non_fast_forward_main"
      ) {
        refreshAll();
      }
    } finally {
      setIsGitHubFetching(false);
    }
  };

  const handleGitHubPush = async () => {
    if (!serverId || !selectedBranch || !api.pushGitHubBranch || !canEdit) {
      return;
    }
    setIsGitHubPushing(true);
    setGithubSyncAlert(null);
    try {
      const res = await api.pushGitHubBranch(serverId, {
        branch_name: selectedBranch,
      });
      setActionSuccess(
        `Pushed branch '${res.branch_name}' (${res.commit_sha.slice(0, 8)}) to GitHub.`,
      );
      refreshAll();
    } catch (err: unknown) {
      const classified = classifyGitHubSyncError(
        err,
        `Failed to push branch '${selectedBranch}' to GitHub.`,
      );
      setGithubSyncAlert(classified);
      if (
        classified.kind === "auth_failed" ||
        classified.kind === "non_fast_forward_main"
      ) {
        refreshAll();
      }
    } finally {
      setIsGitHubPushing(false);
    }
  };

  const activeSandboxBranch =
    sandboxTargetBranch ??
    (startSandboxModal.open
      ? startSandboxModal.branchName
      : stopSandboxModal.open
        ? stopSandboxModal.branchName
        : portSetModal.open
          ? portSetModal.branchName
          : selectedBranch);
  const activeSandboxBranchObj =
    branches.find((b) => b.name === activeSandboxBranch) ?? null;

  return (
    <div className="w-full space-y-5">
      {/* Compact Single-Row Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between border-b border-border-default pb-4">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2.5">
            <Icon name="version-branch" size={22} className="text-accent-primary" />
            <h1 className="text-2xl font-bold text-text-primary">
              Git &amp; Versioning
            </h1>
            {refreshState && (
              <div data-testid="live-deployment-pill" className="text-xs text-text-secondary">
                {liveCommitSha ? (
                  <details>
                    <summary className="cursor-pointer">Live snapshot</summary>
                    <code>Live: {liveCommitSha.slice(0, 8)}</code>
                  </details>
                ) : "Not deployed"}
              </div>
            )}
            {mainHeadSha && liveCommitSha && (
              <span
                data-testid="sync-state-pill"
                className="inline-flex items-center gap-1.5 rounded-full border border-border-default bg-surface-card px-2.5 py-0.5 text-[11px] font-semibold text-text-secondary"
              >
                {mainHeadSha === liveCommitSha ? "Synced" : "Unapplied"}
              </span>
            )}
            {githubStatus?.connected && (
              <button
                type="button"
                onClick={() => setActiveTab("sync")}
                className="inline-flex items-center gap-1 rounded-full border border-status-info-border bg-status-info-bg px-2.5 py-0.5 text-[11px] font-semibold text-status-info hover:opacity-90 cursor-pointer"
              >
                <Icon name="version-branch" size={11} />
                GitHub: {githubStatus.sync_status}
              </button>
            )}
            {!canEdit && (
              <span
                data-testid="versioning-readonly-badge"
                className="inline-flex items-center gap-1 rounded-full border border-border-default bg-surface-elevated px-2.5 py-0.5 text-[11px] font-semibold text-text-muted"
              >
                <Icon name="lock" size={11} />
                Read-only access
              </span>
            )}
          </div>
          <p className="text-xs text-text-muted">
            Test changes in a sandbox before syncing them to the live server.
          </p>
        </div>

        {canEdit && activeTab === "branches" && (
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => {
                setNewBranchSourceCommit(null);
                setIsNewBranchOpen(true);
              }}
              className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover shadow-xs transition-colors cursor-pointer"
            >
              <Icon name="plus" size={13} />
              New Branch
            </button>

            {selectedBranchWritable && (
              <button
                type="button"
                onClick={() => setSnapshotBranch(selectedBranch)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 text-xs font-semibold text-text-primary hover:bg-surface-hover transition-colors cursor-pointer"
              >
                <Icon name="check" size={13} />
                Commit changes ({selectedBranch})
              </button>
            )}
          </div>
        )}
      </div>

      {/* Contextual Recovery Strip (ONLY rendered when undo or recovery pin release is active) */}
      {(refreshState?.can_rollback || canReleasePins) && (
        <div
          data-testid="contextual-recovery-strip"
          className="rounded-xl border border-status-info-border bg-status-info-bg p-3.5 flex flex-wrap items-center justify-between gap-3 text-xs"
        >
          {refreshState?.can_rollback ? (
            <>
              <div className="flex items-center gap-2 text-text-primary">
                <Icon
                  name="restart"
                  size={15}
                  className="text-status-info shrink-0"
                />
                <span>
                  Live server updated to{" "}
                  <code className="font-mono font-semibold">
                    {(
                      liveCommitSha ||
                      refreshState.active_journal?.target_main_sha ||
                      "latest"
                    ).slice(0, 8)}
                  </code>
                  . Previous server files are retained for instant undo.
                </span>
              </div>
              {canEdit && (
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={mutations.rollbackRefresh.isPending}
                    onClick={() => {
                      setRunRollbackHealthGate(false);
                      setShowRollbackConfirm(true);
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-status-warning-border bg-surface-card px-3 py-1.5 font-semibold text-status-warning hover:bg-status-warning-bg disabled:opacity-50 cursor-pointer"
                  >
                    <Icon name="restart" size={12} />
                    {mutations.rollbackRefresh.isPending
                      ? "Undoing..."
                      : "Undo Last Deploy"}
                  </button>
                  {canConfirmUpgrade && (
                    <button
                      type="button"
                      disabled={mutations.confirmUpgrade.isPending}
                      onClick={async () => {
                        try {
                          await mutations.confirmUpgrade.mutateAsync({
                            journal_id: latestJournal?.journal_id,
                          });
                          setActionSuccess(
                            "Deployment confirmed and previous backup freed.",
                          );
                        } catch (err: unknown) {
                          setError(
                            err instanceof Error
                              ? err.message
                              : "Failed to confirm deployment.",
                          );
                        }
                      }}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 font-medium text-text-primary hover:bg-surface-hover disabled:opacity-50 cursor-pointer"
                    >
                      <Icon name="check" size={12} />
                      {mutations.confirmUpgrade.isPending
                        ? "Confirming..."
                        : "Keep & Free Disk Space"}
                    </button>
                  )}
                </div>
              )}
            </>
          ) : (
            <>
              <div className="flex items-center gap-2 text-text-primary">
                <Icon
                  name="lock"
                  size={15}
                  className="text-status-info shrink-0"
                />
                <span>
                  Recovery backup from a previous rollback is still pinned on disk.
                </span>
              </div>
              {canEdit && (
                <button
                  type="button"
                  disabled={mutations.releasePins.isPending}
                  onClick={async () => {
                    try {
                      await mutations.releasePins.mutateAsync({
                        journal_id: latestJournal?.journal_id,
                      });
                      setActionSuccess("Recovery backup pins released.");
                    } catch (err: unknown) {
                      setError(
                        err instanceof Error
                          ? err.message
                          : "Failed to release recovery backup.",
                      );
                    }
                  }}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-card px-3 py-1.5 font-medium text-text-primary hover:bg-surface-hover disabled:opacity-50 cursor-pointer"
                >
                  <Icon name="lock" size={12} />
                  {mutations.releasePins.isPending
                    ? "Releasing..."
                    : "Release Recovery Backup"}
                </button>
              )}
            </>
          )}
        </div>
      )}

      {/* Honest Load / Action Alerts */}
      {(error || loadErrorMsg) && (
        <div
          role="alert"
          className="notice-danger flex items-center justify-between gap-2"
        >
          <div className="flex items-center gap-2">
            <Icon name="alert" size={15} className="shrink-0" />
            <span>{error ?? loadErrorMsg}</span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {loadErrorMsg && (
              <button
                type="button"
                onClick={refreshAll}
                className="rounded border border-status-danger-border bg-surface-card px-2 py-1 text-[11px] font-medium hover:bg-surface-hover cursor-pointer"
              >
                Retry
              </button>
            )}
            {error && (
              <button
                type="button"
                aria-label="Dismiss error"
                onClick={() => setError(null)}
                className="hover:opacity-75 cursor-pointer"
              >
                <Icon name="x" size={15} />
              </button>
            )}
          </div>
        </div>
      )}

      {actionSuccess && (
        <div className="rounded-xl bg-status-success-bg border border-status-success/30 p-3.5 text-xs text-status-success flex items-center justify-between gap-2">
          <span>{actionSuccess}</span>
          <button
            type="button"
            aria-label="Dismiss message"
            onClick={() => setActionSuccess(null)}
            className="hover:opacity-75 cursor-pointer"
          >
            <Icon name="x" size={15} />
          </button>
        </div>
      )}

      {uncommittedWarning && (
        <div
          role="alert"
          data-testid="uncommitted-changes-warning"
          className="notice-warning flex items-start justify-between gap-3"
        >
          <div className="flex items-start gap-2">
            <Icon name="alert" size={14} className="mt-0.5 shrink-0" />
            <span>
              Uncommitted changes in{" "}
              <code className="font-mono font-semibold">
                {uncommittedWarning.branchName}
              </code>{" "}
              were not included. The sandbox is running the last committed snapshot.
            </span>
          </div>
          <button
            type="button"
            onClick={() => setUncommittedWarning(null)}
            aria-label="Dismiss uncommitted changes warning"
            className="rounded p-0.5 hover:bg-status-warning/10 cursor-pointer"
          >
            <Icon name="x" size={14} />
          </button>
        </div>
      )}

      {/* 3-Tab Workspace Navigation */}
      <div
        role="tablist"
        aria-label="Git and Versioning sections"
        className="flex flex-wrap items-center justify-between gap-2 border-b border-border-default pb-2"
      >
        <div className="flex flex-wrap items-center gap-1.5">
          {(
            [
              ["branches", "Branches & Sandboxes", "version-branch"],
              ["snapshots", "Snapshots & Rollback", "clock"],
              ["sync", "Sync & Vault", "lock"],
            ] as const
          ).map(([tabId, label, icon]) => (
            <button
              key={tabId}
              type="button"
              role="tab"
              aria-selected={activeTab === tabId}
              onClick={() => setActiveTab(tabId)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors cursor-pointer ${
                activeTab === tabId
                  ? "bg-accent-primary text-accent-contrast-text shadow-xs"
                  : "text-text-secondary hover:bg-surface-hover hover:text-text-primary"
              }`}
            >
              <Icon name={icon} size={13} />
              <span>{label}</span>
            </button>
          ))}
        </div>

      </div>

      {/* TAB 1: Branches & Sandboxes */}
      {activeTab === "branches" && (
        <BranchCockpitTab
          serverId={serverId}
          branches={branches}
          selectedBranch={selectedBranch}
          onSelectBranch={selectBranch}
          branchRuntime={branchRuntime}
          liveChangesCount={liveChanges?.changes?.length ?? 0}
          liveSha={liveCommitSha}
          deploymentKnown={refreshState != null}
          githubStatus={githubStatus}
          dataTemplates={dataTemplates}
          hasPendingSettings={Boolean(serverDetail?.pending_settings_branch)}
          canEdit={canEdit}
          isDestroyingBranch={
            mutations.destroyBranch.isPending ? destroyConfirmBranch : null
          }
          onOpenConsole={(branchName) => {
            selectBranch(branchName);
            navigate(
              `/servers/${serverId}/console?branch=${encodeURIComponent(branchName)}`,
            );
          }}
          onBrowseFiles={(branchName) => {
            selectBranch(branchName);
            navigate(
              branchName === "main"
                ? `/servers/${serverId}/files?view=live-state`
                : `/servers/${serverId}/files?branch=${encodeURIComponent(branchName)}`,
            );
          }}
          onDeployMainToLive={() =>
            setDeployModalTarget({ open: true, commit: null })
          }
          mainSyncState={refreshState?.main_sync_state ?? null}
          serverRunning={["running", "starting", "online"].includes(
            (serverDetail?.status ?? "").toLowerCase(),
          )}
          onRestartMain={() => void handleUnifiedRestart()}
          onResolveLiveConflict={() => {
            setLiveConflictWasRestart(["running", "starting", "online"].includes((serverDetail?.status ?? "").toLowerCase()));
            setLiveConflictOpen(true);
          }}
          onNewBranch={() => {
            setNewBranchSourceCommit(null);
            setIsNewBranchOpen(true);
          }}
          onOpenSnapshotModal={(branchName) => {
            selectBranch(branchName);
            setSnapshotBranch(branchName);
          }}
          onOpenMergeModal={(sourceBranch) => {
            setMergeSourceBranch(sourceBranch);
            setIsMergeBranchOpen(true);
          }}
          onOpenDiffVsMain={(branchName) =>
            setDiffParams({ from: "main", to: branchName })
          }
          onViewBranchSnapshots={(branchName) => {
            selectBranch(branchName);
            setActiveTab("snapshots");
          }}
          onOpenStartRun={(branchName) => {
            selectBranch(branchName);
            setSandboxTargetBranch(branchName);
            setStartSandboxModal({
              open: true,
              branchName,
              commitSha: null,
            });
          }}
          onOpenStopRun={(branchName, runtimeId) => {
            selectBranch(branchName);
            setSandboxTargetBranch(branchName);
            setStopSandboxModal({ open: true, branchName, runtimeId });
          }}
          onOpenPortSet={(branchName, portSet) => {
            selectBranch(branchName);
            setSandboxTargetBranch(branchName);
            setPortSetModal({ open: true, branchName, portSet });
          }}
          onOpenConsoleActivity={(branchName, tab) => {
            selectBranch(branchName);
            setBranchConsoleModal({ branchName, tab });
          }}
          onOpenSaveTemplate={(branchName, runtimeId) => {
            selectBranch(branchName);
            setSaveTemplateRuntimeId(runtimeId ?? null);
            setDataTemplatesModalMode("save-branch");
          }}
          onDestroyContainer={(branchName) =>
            setDestroyConfirmBranch(branchName)
          }
          onOpenProtection={(branch) => setProtectionModalBranch(branch)}
          onArchiveBranch={(branch) => setArchiveConfirmBranch(branch)}
          onDeleteBranch={(branch) => setDeleteConfirmBranch(branch)}
        />
      )}

      {/* TAB 2: Snapshots & Rollback */}
      {activeTab === "snapshots" && (
        <div className="space-y-4" data-testid="snapshots-rollback-tab">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border-default bg-surface-card p-3">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-xs font-semibold text-text-secondary mr-1">
                Branch:
              </span>
              {branches.map((b) => (
                <button
                  key={b.name}
                  type="button"
                  onClick={() => selectBranch(b.name)}
                  className={`rounded-lg px-2.5 py-1 font-mono text-xs font-medium cursor-pointer transition-colors ${
                    selectedBranch === b.name
                      ? "bg-accent-primary text-accent-contrast-text"
                      : "border border-border-default bg-surface-page text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                  }`}
                >
                  {b.name}
                </button>
              ))}
            </div>

            {canEdit && selectedBranchWritable && (
              <button
                type="button"
                onClick={() => setSnapshotBranch(selectedBranch)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover cursor-pointer"
              >
                <Icon name="plus" size={12} />
                Commit changes
              </button>
            )}
          </div>

          <CommitTimeline
            key={selectedBranch}
            serverId={serverId}
            commits={commits}
            tags={tags}
            selectedBranch={selectedBranch}
            unmergedCommitsCount={
              branches.find((b) => b.name === selectedBranch)
                ?.unmerged_commits_count
            }
            headCommitId={
              branches.find((b) => b.name === selectedBranch)?.head_commit_id ??
              null
            }
            liveCommitSha={liveCommitSha}
            canEdit={canEdit}
            isLoading={commitsQuery.isLoading}
            onTagCommit={(commitId) => setTagModalCommitId(commitId)}
            onRestoreToLive={(commit) =>
              setDeployModalTarget({ open: true, commit })
            }
            onCreateBranchFromCommit={(commit) => {
              setNewBranchName("");
              setNewBranchSourceCommit({
                sha: commit.id,
                shortSha: commit.id.slice(0, 8),
                message: commit.message || "(No commit message)",
              });
              setIsNewBranchOpen(true);
            }}
          />
        </div>
      )}

      {/* TAB 3: Sync & Vault */}
      {activeTab === "sync" && (
        <SyncAndVaultTab
          serverId={serverId}
          selectedBranch={selectedBranch}
          branches={branches}
          canEdit={canEdit}
          settings={settings}
          isSavingRetention={mutations.updateSettings.isPending}
          onSaveRetention={async (policy) => {
            await mutations.updateSettings.mutateAsync({
              previous_tree_retention: policy,
            });
          }}
          githubStatus={githubStatus}
          isGitHubFetching={isGitHubFetching}
          isGitHubPushing={isGitHubPushing}
          githubSyncAlert={githubSyncAlert}
          onDismissSyncAlert={() => setGithubSyncAlert(null)}
          onFetchNow={handleGitHubFetch}
          onPushBranch={handleGitHubPush}
          onOpenConnectGitHub={() => setIsConnectGitHubOpen(true)}
          onOpenRotateGitHub={() => setIsRotateGitHubOpen(true)}
          onOpenDisconnectGitHub={() => setIsDisconnectGitHubOpen(true)}
          onOpenWebhookDeliveries={() => setIsWebhookDeliveriesOpen(true)}
          dataTemplates={dataTemplates}
          onOpenCreateTemplate={() => setDataTemplatesModalMode("list")}
          onDeleteTemplate={async (templateId) => {
            await api.deleteDataTemplate(serverId, templateId);
            refreshAll();
          }}
        />
      )}

      {/* Confirmation Dialogs */}
      <ConfirmDialog
        open={showRollbackConfirm}
        title="Undo Last Live Deployment?"
        description="Stops the live server and restores the previous server files and live world/plugin data snapshot, with live step progress. Start the server again when ready."
        confirmLabel="Undo Last Deploy"
        variant="danger"
        isPending={mutations.rollbackRefresh.isPending}
        onConfirm={async () => {
          try {
            setError(null);
            setActionSuccess(null);
            const res = await mutations.rollbackRefresh.mutateAsync({
              journal_id:
                refreshState?.active_journal?.journal_id ??
                latestJournal?.journal_id,
              reason: "operator_requested",
              background: true,
              run_health_gate: runRollbackHealthGate,
            });
            setShowRollbackConfirm(false);
            setRunRollbackHealthGate(false);
            if (res?.operation_id) {
              setTrackedOp({
                id: res.operation_id,
                kind: "rollback",
                label: "previous deployment",
              });
              return;
            }
            setActionSuccess("Reverted live server to previous deployment.");
          } catch (err: unknown) {
            setShowRollbackConfirm(false);
            setRunRollbackHealthGate(false);
            setError(
              err instanceof Error ? err.message : "Undo deploy failed.",
            );
          }
        }}
        onCancel={() => {
          setShowRollbackConfirm(false);
          setRunRollbackHealthGate(false);
        }}
      >
        <label
          htmlFor="rollback-run-health-gate"
          data-testid="rollback-run-health-gate-row"
          className="flex items-start gap-2.5 rounded-lg border border-border-default bg-surface-page p-3 cursor-pointer"
        >
          <input
            id="rollback-run-health-gate"
            data-testid="rollback-run-health-gate"
            type="checkbox"
            checked={runRollbackHealthGate}
            onChange={(e) => setRunRollbackHealthGate(e.target.checked)}
            disabled={mutations.rollbackRefresh.isPending}
            className="mt-0.5 h-3.5 w-3.5 rounded border-border-default accent-accent-primary cursor-pointer"
          />
          <span className="space-y-0.5 text-xs">
            <span className="block font-semibold text-text-primary">
              Boot check
            </span>
            <span className="block text-[11px] text-text-muted">
              Off: restores the previous files and leaves the server stopped. On:
              starts the restored version to check it boots cleanly.
            </span>
          </span>
        </label>
      </ConfirmDialog>

      <ConfirmDialog
        open={Boolean(destroyConfirmBranch)}
        title={`Destroy container for "${destroyConfirmBranch}"?`}
        description="Removes this branch's Docker container and /data export and releases its Host Port Set while keeping Git commits."
        confirmLabel="Destroy Container"
        variant="danger"
        isPending={mutations.destroyBranch.isPending}
        onConfirm={async () => {
          const target = destroyConfirmBranch;
          if (!target) return;
          try {
            await mutations.destroyBranch.mutateAsync(target);
            setDestroyConfirmBranch(null);
            setActionSuccess(`Destroyed container for branch '${target}'.`);
          } catch (err: unknown) {
            setDestroyConfirmBranch(null);
            setError(
              err instanceof Error
                ? err.message
                : "Failed to destroy branch container.",
            );
          }
        }}
        onCancel={() => setDestroyConfirmBranch(null)}
      />

      <ConfirmDialog
        open={Boolean(archiveConfirmBranch)}
        title={`Archive branch "${archiveConfirmBranch?.name}"?`}
        description="Archived branches become read-only and their worktree is removed while preserving Git commit history."
        confirmLabel="Archive Branch"
        variant="danger"
        isPending={mutations.archiveBranch.isPending}
        onConfirm={async () => {
          const target = archiveConfirmBranch;
          if (!target) return;
          try {
            await mutations.archiveBranch.mutateAsync(target.name);
            setArchiveConfirmBranch(null);
            setActionSuccess(`Branch '${target.name}' archived.`);
          } catch (err: unknown) {
            setArchiveConfirmBranch(null);
            setError(
              err instanceof Error ? err.message : "Failed to archive branch.",
            );
          }
        }}
        onCancel={() => setArchiveConfirmBranch(null)}
      />

      <ConfirmDialog
        open={Boolean(deleteConfirmBranch)}
        title={`Delete branch "${deleteConfirmBranch?.name}"?`}
        description="Permanently removes this branch's worktree, Git ref, and any stopped sandbox container. Commits already merged into main remain intact."
        confirmLabel="Delete Branch"
        variant="danger"
        isPending={mutations.deleteBranch.isPending}
        onConfirm={async () => {
          const target = deleteConfirmBranch;
          if (!target) return;
          const wasActiveBranch =
            selectedBranch === target.name ||
            candidateBranch === target.name ||
            branchCtx?.branch === target.name;
          try {
            await mutations.deleteBranch.mutateAsync(target.name);
            setDeleteConfirmBranch(null);
            if (wasActiveBranch) {
              selectBranch("main");
            }
            setActionSuccess(`Branch '${target.name}' deleted.`);
          } catch (err: unknown) {
            setDeleteConfirmBranch(null);
            const errObj = err as { detail?: unknown; message?: string } | null;
            const msg =
              errObj?.message ||
              (err instanceof Error ? err.message : "Failed to delete branch.");
            const detail =
              errObj?.detail &&
              typeof errObj.detail === "object" &&
              !Array.isArray(errObj.detail)
                ? (errObj.detail as Record<string, unknown>)
                : null;
            const isUnmerged =
              target.name !== "main" &&
              (detail?.reason === "unmerged_commits" ||
                msg.toLowerCase().includes("not merged into main"));
            if (isUnmerged) {
              const rawCount = detail?.unmerged_commits_count;
              const count =
                typeof rawCount === "number" && Number.isFinite(rawCount)
                  ? rawCount
                  : typeof target.unmerged_commits_count === "number"
                    ? target.unmerged_commits_count
                    : null;
              setForceDeleteConfirm({
                branch: target,
                unmergedCount: count,
                message: msg,
              });
            } else {
              setError(msg);
            }
          }
        }}
        onCancel={() => setDeleteConfirmBranch(null)}
      />

      <ConfirmDialog
        open={Boolean(forceDeleteConfirm)}
        title={`Force delete "${forceDeleteConfirm?.branch.name}"?`}
        description={
          forceDeleteConfirm?.unmergedCount !== null &&
          (forceDeleteConfirm?.unmergedCount ?? 0) > 0
            ? `Branch "${forceDeleteConfirm?.branch.name}" has ${forceDeleteConfirm?.unmergedCount} unmerged commit${forceDeleteConfirm?.unmergedCount === 1 ? "" : "s"} ahead of main. Force deleting will permanently discard those commits and remove its worktree.`
            : `${forceDeleteConfirm?.message ?? "This branch has unmerged commits."} Force deleting will permanently discard those commits and remove its worktree.`
        }
        confirmLabel="Force Delete Branch"
        variant="danger"
        isPending={mutations.deleteBranch.isPending}
        onConfirm={async () => {
          const target = forceDeleteConfirm?.branch;
          if (!target) return;
          const wasActiveBranch =
            selectedBranch === target.name ||
            candidateBranch === target.name ||
            branchCtx?.branch === target.name;
          try {
            await mutations.deleteBranch.mutateAsync({
              branchName: target.name,
              force: true,
            });
            setForceDeleteConfirm(null);
            if (wasActiveBranch) {
              selectBranch("main");
            }
            setActionSuccess(`Branch '${target.name}' force-deleted.`);
          } catch (err: unknown) {
            setForceDeleteConfirm(null);
            setError(
              err instanceof Error
                ? err.message
                : "Failed to force delete branch.",
            );
          }
        }}
        onCancel={() => setForceDeleteConfirm(null)}
      />

      {/* Modals */}
      <CreateBranchModal
        isOpen={isNewBranchOpen}
        branchName={newBranchName}
        onBranchNameChange={setNewBranchName}
        onSubmit={handleCreateBranch}
        onClose={() => {
          setIsNewBranchOpen(false);
          setNewBranchSourceCommit(null);
        }}
        isPending={mutations.createBranch.isPending}
        sourceCommit={newBranchSourceCommit}
      />

      <CreateCommitModal
        isOpen={Boolean(snapshotBranch)}
        message={newCommitMessage}
        onMessageChange={setNewCommitMessage}
        forceBypass={commitForceBypass}
        onForceBypassChange={setCommitForceBypass}
        forceReason={commitForceReason}
        onForceReasonChange={setCommitForceReason}
        selectedBranch={snapshotBranch ?? selectedBranch}
        currentBranchObj={snapshotBranchObj}
        isDirectCommitBlocked={isDirectCommitBlocked}
        allowForceBypass={allowForceBypass}
        onSubmit={handleCreateCommit}
        onClose={() => setSnapshotBranch(null)}
        isPending={mutations.createCommit.isPending}
      />

      <DeployLiveModal
        serverId={serverId}
        isOpen={deployModalTarget.open}
        targetCommit={deployModalTarget.commit}
        mainHeadSha={mainBranchObj?.head_commit_id}
        isPending={mutations.refreshServer.isPending}
        serverRunning={
          !serverStoppedConfirmed &&
          ["running", "starting", "online"].includes(
            (serverDetail?.status ?? "").toLowerCase(),
          )
        }
        initialBootCheck={deployBootCheck}
        onRestoreConfirm={handleRestoreConfirm}
        onConfirm={handleDeployOrRestore}
        onClose={() => {
          startAfterApplyRef.current = false;
          setDeployModalTarget({ open: false, commit: null });
          setDeployBootCheck(false);
          setServerStoppedConfirmed(false);
        }}
      />

      {(liveConflictOpen || resolveRequested) && canEdit && (
        <ConflictResolutionModal
          serverId={serverId}
          serverRunning={resolveRequested
            ? ["running", "starting", "online"].includes(serverDetailStatus)
            : liveConflictWasRestart}
          onClose={closeLiveConflict}
        />
      )}

      <MergeBranchModal
        isOpen={isMergeBranchOpen}
        serverId={serverId}
        branches={branches}
        selectedBranch={selectedBranch}
        initialSourceBranch={mergeSourceBranch}
        serverRunning={["running", "starting", "online"].includes(
          (serverDetail?.status ?? "").toLowerCase(),
        )}
        onMerged={refreshAll}
        onSourceBranchDeleted={(deletedName) => {
          if (
            selectedBranch === deletedName ||
            candidateBranch === deletedName ||
            branchCtx?.branch === deletedName
          ) {
            selectBranch("main");
          }
          refreshAll();
        }}
        onRestartMain={() => void handleUnifiedRestart()}
        onBootCheckBranch={(branch) => {
          setIsMergeBranchOpen(false);
          setMergeSourceBranch(null);
          selectBranch(branch);
          setSandboxTargetBranch(branch);
          setStartSandboxModal({ open: true, branchName: branch, commitSha: null });
        }}
        onClose={() => {
          setIsMergeBranchOpen(false);
          setMergeSourceBranch(null);
        }}
      />

      {protectionModalBranch && (
        <BranchProtectionModal
          isOpen={Boolean(protectionModalBranch)}
          onClose={() => setProtectionModalBranch(null)}
          serverId={serverId}
          branch={protectionModalBranch}
          canEdit={canEdit}
          onProtectionUpdated={refreshAll}
        />
      )}

      {tagModalCommitId && (
        <CreateTagModal
          isOpen={Boolean(tagModalCommitId)}
          onClose={() => setTagModalCommitId(null)}
          serverId={serverId}
          commitId={tagModalCommitId}
          onTagCreated={refreshAll}
        />
      )}

      {diffParams && (
        <CommitDiffModal
          isOpen={Boolean(diffParams)}
          onClose={() => setDiffParams(null)}
          serverId={serverId}
          fromCommitId={diffParams.from}
          toCommitId={diffParams.to}
          serverType={commits.find((c) => c.id === diffParams.to)?.manifest?.server_type || serverDetail?.server_type}
          minecraftVersion={commits.find((c) => c.id === diffParams.to)?.manifest?.minecraft_version || serverDetail?.minecraft_version}
          parentCommitIds={diffParams.parentIds}
          headCommitId={commits[0]?.id ?? null}
        />
      )}

      {serverId && (
        <StartBranchRunModal
          isOpen={startSandboxModal.open}
          serverId={serverId}
          branchName={startSandboxModal.branchName || activeSandboxBranch}
          commitSha={startSandboxModal.commitSha}
          dataTemplates={dataTemplates}
          portSet={
            (startSandboxModal.branchName === selectedBranch
              ? branchRuntime?.port_set
              : null) ??
            activeSandboxBranchObj?.port_set ??
            null
          }
          onStarted={(result) => {
            if (result.uncommitted_changes_warning) {
              setUncommittedWarning({
                branchName: result.branch_name,
                commitSha: result.commit_sha,
              });
            }
            setActionSuccess(
              `Sandbox started for '${result.branch_name}' (${result.commit_sha.slice(0, 8)}).`,
            );
            refreshAll();
          }}
          onClose={() =>
            setStartSandboxModal({
              open: false,
              branchName: "",
              commitSha: null,
            })
          }
        />
      )}

      {serverId && (
        <StopBranchRunModal
          isOpen={stopSandboxModal.open}
          serverId={serverId}
          branchName={stopSandboxModal.branchName || activeSandboxBranch}
          runtimeId={stopSandboxModal.runtimeId}
          onStopped={(result) => {
            setActionSuccess(
              result.saved_template_name
                ? `Stopped sandbox '${result.branch_name}' and saved template '${result.saved_template_name}'.`
                : `Stopped sandbox for '${result.branch_name}'.`,
            );
            refreshAll();
          }}
          onClose={() =>
            setStopSandboxModal({
              open: false,
              branchName: "",
              runtimeId: null,
            })
          }
        />
      )}

      {serverId && (
        <BranchPortSetModal
          isOpen={portSetModal.open}
          serverId={serverId}
          branchName={portSetModal.branchName || activeSandboxBranch}
          portSet={portSetModal.portSet}
          onUpdated={(portSet) => {
            setActionSuccess(
              `Updated ports for '${portSetModal.branchName || activeSandboxBranch}' (Game ${portSet.game_port}, RCON ${portSet.rcon_port}).`,
            );
            refreshAll();
          }}
          onClose={() =>
            setPortSetModal({ open: false, branchName: "", portSet: null })
          }
        />
      )}

      {serverId && (
        <DataTemplatesModal
          isOpen={dataTemplatesModalMode !== "closed"}
          serverId={serverId}
          branches={branches}
          selectedBranch={selectedBranch}
          initialMode={
            dataTemplatesModalMode === "save-branch" ? "save-branch" : "list"
          }
          activeRuntimeId={saveTemplateRuntimeId}
          onTemplatesChanged={refreshAll}
          onClose={() => {
            setDataTemplatesModalMode("closed");
            setSaveTemplateRuntimeId(null);
          }}
        />
      )}

      {serverId && branchConsoleModal && (
        <BranchConsoleActivityModal
          isOpen={Boolean(branchConsoleModal)}
          serverId={serverId}
          branchName={branchConsoleModal.branchName}
          isRuntimeActive={Boolean(
            (() => {
              const targetObj = branches.find(
                (b) => b.name === branchConsoleModal.branchName,
              );
              const rtStatus =
                (branchConsoleModal.branchName === selectedBranch
                  ? branchRuntime?.runtime_status
                  : targetObj?.runtime_status) ?? "stopped";
              return rtStatus === "running" || rtStatus === "starting";
            })(),
          )}
          initialTab={branchConsoleModal.tab}
          onClose={() => setBranchConsoleModal(null)}
        />
      )}

      {serverId && (
        <ConnectGitHubModal
          isOpen={isConnectGitHubOpen}
          serverId={serverId}
          onConnected={() => {
            setGithubSyncAlert(null);
            setActionSuccess("Connected GitHub repository.");
            refreshAll();
          }}
          onClose={() => setIsConnectGitHubOpen(false)}
        />
      )}

      {serverId && (
        <RotateGitHubCredentialsModal
          isOpen={isRotateGitHubOpen}
          serverId={serverId}
          currentStatus={githubStatus}
          onRotated={() => {
            setGithubSyncAlert(null);
            setActionSuccess("Rotated GitHub credentials.");
            refreshAll();
          }}
          onClose={() => setIsRotateGitHubOpen(false)}
        />
      )}

      {serverId && (
        <DisconnectGitHubModal
          isOpen={isDisconnectGitHubOpen}
          serverId={serverId}
          remoteUrl={githubStatus?.remote_url ?? null}
          onDisconnected={() => {
            setGithubSyncAlert(null);
            setActionSuccess(
              "Disconnected from GitHub (local Git history preserved).",
            );
            refreshAll();
          }}
          onClose={() => setIsDisconnectGitHubOpen(false)}
        />
      )}

      {serverId && (
        <GitHubWebhookDeliveriesModal
          isOpen={isWebhookDeliveriesOpen}
          serverId={serverId}
          webhookEnabled={Boolean(githubStatus?.webhook_enabled)}
          webhookPath={githubStatus?.webhook_path ?? null}
          canEdit={canEdit}
          onRedelivered={(res) => {
            setActionSuccess(
              `Webhook delivery ${res.delivery_id} (${res.status}).`,
            );
            refreshAll();
          }}
          onClose={() => setIsWebhookDeliveriesOpen(false)}
        />
      )}
    </div>
  );
}

export function ServerVersioningPage() {
  const existingClient = useContext(QueryClientContext);
  const fallbackClient = useMemo(
    () =>
      existingClient ??
      new QueryClient({
        defaultOptions: {
          queries: { retry: false },
        },
      }),
    [existingClient],
  );

  if (existingClient) {
    return <ServerVersioningPageInner />;
  }

  return (
    <QueryClientProvider client={fallbackClient}>
      <ServerVersioningPageInner />
    </QueryClientProvider>
  );
}
