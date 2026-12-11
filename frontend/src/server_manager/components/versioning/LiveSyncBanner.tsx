import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Icon } from "@/components/ui/Icon";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import {
  useVersioningBranches,
  useVersioningMutations,
  useVersioningRefreshState,
} from "@/server_manager/hooks/useVersioning";
import type { EditSelection } from "@/server_manager/types/editPreview";
import { isLiveSyncConflictError, resolveMainSyncState } from "@/server_manager/utils/liveSync";
import { DeployLiveModal } from "./VersioningModals";

export interface LiveSyncBannerProps {
  serverId: string;
  serverRunning?: boolean;
}

export function LiveSyncBanner({ serverId, serverRunning = false }: LiveSyncBannerProps) {
  const branchCtx = useServerBranchContext();
  const { canVersioning } = useAuthPermissions();
  const queryClient = useQueryClient();
  const [conflictOpen, setConflictOpen] = useState(false);

  const isMainView = !branchCtx || branchCtx.branch === "main";
  const isAdvanced = !branchCtx || branchCtx.serverMode !== "simple";
  const enabled = Boolean(serverId) && isMainView && isAdvanced;

  const branchesQuery = useVersioningBranches(serverId, enabled);
  const refreshStateQuery = useVersioningRefreshState(serverId, enabled);
  const mutations = useVersioningMutations(serverId);

  const restartMutation = useMutation({
    mutationFn: (id: string) => createAuthenticatedApi().restartServer(id),
    onSuccess: (_data, id) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.servers.detail(id) });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.versioning.refresh(id),
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.versioning.branches(id),
      });
    },
    onError: (err) => {
      if (isLiveSyncConflictError(err)) {
        setConflictOpen(true);
      }
    },
  });

  const branches = Array.isArray(branchesQuery.data) ? branchesQuery.data : [];
  const mainHeadSha = branches.find((b) => b.name === "main")?.head_commit_id ?? null;

  const refreshState = refreshStateQuery.data ?? null;
  const liveCommitSha = refreshState?.live_commit_sha ?? null;
  const syncState = resolveMainSyncState(
    refreshState?.main_sync_state,
    mainHeadSha,
    liveCommitSha,
  );

  if (!enabled || !syncState || syncState === "current") {
    return null;
  }

  const canEdit = canVersioning(serverId);

  const handleResolve = async (
    selection: EditSelection,
    targetCommitSha: string,
    runHealthGate: boolean,
    options?: { applyToLive: boolean; startAfterApply: boolean },
  ) => {
    await mutations.refreshServer.mutateAsync({
      edit_selection: selection,
      background: true,
      run_health_gate: runHealthGate,
      target_main_sha: targetCommitSha,
      ...(options && !options.applyToLive ? { apply_to_live: false } : {}),
      ...(options?.startAfterApply ? { start_after_apply: true } : {}),
    });
    setConflictOpen(false);
    void queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.refresh(serverId),
    });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.branches(serverId),
    });
  };

  const bannerText =
    syncState === "sync"
      ? serverRunning
        ? "Pending changes on main"
        : "Pending changes sync on Start"
      : syncState === "conflict"
        ? "Live file conflict with main"
        : syncState === "diverged"
          ? "Live diverged from main"
          : "Uncommitted changes on main";

  return (
    <>
      <div
        role="status"
        data-testid="live-sync-banner"
        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-status-warning-border bg-status-warning-bg px-4 py-2.5 text-xs"
      >
        <div className="flex items-center gap-2 text-text-primary">
          <Icon name="alert" size={15} className="text-status-warning shrink-0" />
          <span>
            <strong className="font-semibold">{bannerText}</strong>
          </span>
        </div>
        {canEdit && syncState === "sync" && serverRunning && (
          <button
            type="button"
            data-testid="live-sync-restart-btn"
            disabled={restartMutation.isPending}
            onClick={() => restartMutation.mutate(serverId)}
            className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 transition-colors cursor-pointer shrink-0"
          >
            <Icon name="restart" size={12} />
            Restart
          </button>
        )}
        {canEdit && syncState === "conflict" && (
          <button
            type="button"
            data-testid="live-sync-resolve-btn"
            onClick={() => setConflictOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 transition-colors cursor-pointer shrink-0"
          >
            Resolve
          </button>
        )}
      </div>

      <DeployLiveModal
        serverId={serverId}
        isOpen={conflictOpen}
        targetCommit={null}
        mainHeadSha={mainHeadSha}
        isPending={mutations.refreshServer.isPending}
        serverRunning={serverRunning}
        conflictMode
        onConfirm={handleResolve}
        onClose={() => setConflictOpen(false)}
      />
    </>
  );
}
