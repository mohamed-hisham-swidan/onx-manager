import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { toast } from "@/stores/toastStore";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Action failed";
}

export interface UseAddonBranchActionsOptions {
  serverId: string;
  activeBranch?: string;
  gitBacked: boolean;
  /** Singular label used in commit messages, e.g. "plugin" or "mod". */
  kindLabel: string;
  /** Lockfile commit message recorded on the working branch. */
  commitMessage: string;
}

/**
 * Shared branch helpers for the add-on list pages: discovering the first
 * working branch, quickly creating one, and committing lockfile changes
 * from a dirty working branch.
 */
export function useAddonBranchActions({
  serverId,
  activeBranch,
  gitBacked,
  kindLabel,
  commitMessage,
}: UseAddonBranchActionsOptions) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const branchCtx = useServerBranchContext();

  const branchesQuery = useQuery({
    queryKey: queryKeys.versioning.branches(serverId),
    queryFn: () => api.getServerBranches(serverId),
    enabled: Boolean(serverId && gitBacked),
  });
  const firstWorkingBranch = useMemo(
    () => (branchesQuery.data ?? []).find((b) => b.name !== "main")?.name ?? null,
    [branchesQuery.data],
  );

  const [quickBranchName, setQuickBranchName] = useState("");
  const createBranchMutation = useMutation({
    mutationFn: (name: string) => api.createServerBranch(serverId, { name }),
    onSuccess: (_created, branchName) => {
      setQuickBranchName("");
      queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) });
      branchCtx?.setBranch(branchName);
      toast("success", "Branch created", `Switched to working branch "${branchName}".`);
    },
    onError: (err) => toast("error", "Create branch failed", errorMessage(err)),
  });

  const commitMutation = useMutation({
    mutationFn: async () => {
      const scan = await api.scanLiveChanges(serverId, activeBranch!, { includeDiff: true })
        .catch(() => null);
      return api.createServerCommit(serverId, {
        branch_name: activeBranch!,
        message: scan?.suggested_message?.trim() || commitMessage,
      });
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: queryKeys.plugins.list(serverId, activeBranch),
      });
      queryClient.invalidateQueries({ queryKey: queryKeys.versioning.commits(serverId) });
      queryClient.invalidateQueries({ queryKey: queryKeys.versioning.liveChanges(serverId, activeBranch!) });
      if (activeBranch && activeBranch !== "main") {
        queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branchRuntime(serverId, activeBranch) });
      }
      queryClient.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) });
      toast("success", "Changes committed", `Committed ${kindLabel} changes to "${activeBranch}".`);
    },
    onError: (err) => toast("error", "Commit failed", errorMessage(err)),
  });

  return {
    firstWorkingBranch,
    quickBranchName,
    setQuickBranchName,
    createBranchMutation,
    commitMutation,
  };
}
