import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Icon } from "@/components/ui/Icon";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import {
  useVersioningBranches,
  useVersioningRefreshState,
} from "@/server_manager/hooks/useVersioning";
import { isLiveSyncConflictError, resolveMainSyncState } from "@/server_manager/utils/liveSync";
import { ConflictResolutionModal } from "./ConflictResolutionModal";

export interface LiveSyncBannerProps {
  serverId: string;
  serverRunning?: boolean;
  branchHead?: string | null;
  activeCommit?: string | null;
  onRestart?: () => void;
  restartDisabled?: boolean;
}

export function LiveSyncBanner({
  serverId, serverRunning = false, branchHead, activeCommit, onRestart, restartDisabled,
}: LiveSyncBannerProps) {
  const branchCtx = useServerBranchContext();
  const { canVersioning } = useAuthPermissions();
  const queryClient = useQueryClient();
  const [conflictOpen, setConflictOpen] = useState(false);

  const isMainView = !branchCtx || branchCtx.branch === "main";
  const isAdvanced = !branchCtx || branchCtx.serverMode !== "simple";
  const enabled = Boolean(serverId) && isMainView && isAdvanced;

  const branchesQuery = useVersioningBranches(serverId, enabled);
  const refreshStateQuery = useVersioningRefreshState(serverId, enabled);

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

  if (!isMainView && isAdvanced && serverRunning && branchHead && activeCommit && branchHead !== activeCommit) {
    return (
      <div role="status" data-testid="live-sync-banner"
        className="flex items-center justify-between gap-3 rounded-xl border border-border-subtle bg-surface-muted px-4 py-2 text-sm text-text-primary">
        <span className="truncate">Changes on <strong>{branchCtx.branch}</strong> aren&apos;t active yet — restart to apply.</span>
        {onRestart && (
          <button type="button" data-testid="live-sync-restart-btn" disabled={restartDisabled}
            onClick={onRestart}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-lg px-3 py-1.5 font-semibold hover:bg-surface-hover disabled:opacity-50">
            <Icon name="restart" size={14} /> Restart
          </button>
        )}
      </div>
    );
  }

  if (!enabled || (!conflictOpen && (!syncState || syncState === "current"))) {
    return null;
  }

  const canEdit = canVersioning(serverId);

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
      {syncState && syncState !== "current" && <div
        role="status"
        data-testid="live-sync-banner"
        className="notice-warning flex flex-wrap items-center justify-between gap-3"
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
      </div>}

      {conflictOpen && canEdit && (
        <ConflictResolutionModal
          serverId={serverId}
          serverRunning={serverRunning}
          onClose={() => setConflictOpen(false)}
        />
      )}
    </>
  );
}
