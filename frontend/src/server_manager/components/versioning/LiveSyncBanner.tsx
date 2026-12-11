import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Icon } from "@/components/ui/Icon";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { queryKeys } from "@/services/queryClient";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import {
  useVersioningBranches,
  useVersioningMutations,
  useVersioningRefreshState,
} from "@/server_manager/hooks/useVersioning";
import type { EditSelection } from "@/server_manager/types/editPreview";
import { DeployLiveModal } from "./VersioningModals";

export interface LiveSyncBannerProps {
  serverId: string;
  serverRunning?: boolean;
}

/**
 * Warns when merged ``main`` commits are not yet applied to the live server
 * directory, so the Console Start button can never silently boot stale
 * files while the Plugins/Mods views already show the merged tree.
 */
export function LiveSyncBanner({ serverId, serverRunning = false }: LiveSyncBannerProps) {
  const branchCtx = useServerBranchContext();
  const { canVersioning } = useAuthPermissions();
  const queryClient = useQueryClient();
  const [deployOpen, setDeployOpen] = useState(false);

  const isMainView = !branchCtx || branchCtx.branch === "main";
  const isAdvanced = !branchCtx || branchCtx.serverMode !== "simple";
  const enabled = Boolean(serverId) && isMainView && isAdvanced;

  const branchesQuery = useVersioningBranches(serverId, enabled);
  const refreshStateQuery = useVersioningRefreshState(serverId, enabled);
  const mutations = useVersioningMutations(serverId);

  const branches = Array.isArray(branchesQuery.data) ? branchesQuery.data : [];
  const mainHeadSha = branches.find((b) => b.name === "main")?.head_commit_id ?? null;

  const refreshState = refreshStateQuery.data ?? null;
  const liveCommitSha = refreshState?.live_commit_sha ?? null;

  const hasUnappliedMainChanges = Boolean(
    mainHeadSha && liveCommitSha && mainHeadSha !== liveCommitSha,
  );

  if (!enabled || !hasUnappliedMainChanges) {
    return null;
  }

  const canEdit = canVersioning(serverId);

  const handleApply = async (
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
    setDeployOpen(false);
    void queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.refresh(serverId),
    });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.versioning.branches(serverId),
    });
  };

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
            <strong className="font-semibold">Unapplied changes on main</strong>
          </span>
        </div>
        {canEdit && (
          <button
            type="button"
            data-testid="live-sync-apply-btn"
            onClick={() => setDeployOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg bg-accent-primary px-3 py-1.5 text-xs font-semibold text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50 transition-colors cursor-pointer shrink-0"
          >
            <Icon name="upload" size={12} />
            Apply
          </button>
        )}
      </div>

      <DeployLiveModal
        serverId={serverId}
        isOpen={deployOpen}
        targetCommit={null}
        mainHeadSha={mainHeadSha}
        isPending={mutations.refreshServer.isPending}
        serverRunning={serverRunning}
        onConfirm={handleApply}
        onClose={() => setDeployOpen(false)}
      />
    </>
  );
}
