import { useMemo } from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import type {
  VersioningSettingsRequest,
  CreateBranchRequest,
  CreateCommitRequest,
  RefreshServerRequest,
  RollbackRefreshRequest,
  ConfirmUpgradeRequest,
} from "@/server_manager/types";

export async function invalidateVersioningScope(
  qc: QueryClient,
  serverId: string,
  branchName?: string,
): Promise<void> {
  const tasks: Array<Promise<unknown>> = [
    qc.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) }),
    qc.invalidateQueries({ queryKey: queryKeys.versioning.commits(serverId) }),
    qc.invalidateQueries({ queryKey: queryKeys.versioning.tags(serverId) }),
    qc.invalidateQueries({ queryKey: queryKeys.versioning.refresh(serverId) }),
    qc.invalidateQueries({ queryKey: queryKeys.versioning.dataTemplates(serverId) }),
    qc.invalidateQueries({ queryKey: queryKeys.versioning.githubStatus(serverId) }),
    qc.invalidateQueries({ queryKey: queryKeys.servers.all }),
    qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) }),
  ];
  if (branchName) {
    tasks.push(
      qc.invalidateQueries({ queryKey: queryKeys.exposure.server(serverId, branchName) }),
      qc.invalidateQueries({
        queryKey: queryKeys.versioning.branchRuntime(serverId, branchName),
      }),
      qc.invalidateQueries({
        queryKey: queryKeys.versioning.liveChanges(serverId, branchName),
      }),
    );
  }
  await Promise.all(tasks);
}

export function useVersioningBranches(serverId: string, enabled = true) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.branches(serverId),
    queryFn: () => api.getServerBranches(serverId),
    enabled: Boolean(serverId) && enabled,
  });
}

export function useVersioningCommits(
  serverId: string,
  branchName: string,
  enabled = true,
) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.commitsByBranch(serverId, branchName),
    queryFn: () => api.getServerCommits(serverId, undefined, 100, branchName),
    enabled: Boolean(serverId && branchName) && enabled,
  });
}

export function useVersioningTags(serverId: string, enabled = true) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.tags(serverId),
    queryFn: () =>
      typeof api.getServerTags === "function"
        ? api.getServerTags(serverId)
        : Promise.resolve([]),
    enabled: Boolean(serverId) && enabled,
  });
}

export function useVersioningRefreshState(serverId: string, enabled = true) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.refresh(serverId),
    queryFn: () =>
      typeof api.getRefreshState === "function"
        ? api.getRefreshState(serverId)
        : Promise.resolve(null),
    enabled: Boolean(serverId) && enabled,
  });
}

export function useVersioningSettings(serverId: string, enabled = true) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.settings(serverId),
    queryFn: () =>
      typeof api.getVersioningSettings === "function"
        ? api.getVersioningSettings(serverId)
        : Promise.resolve(null),
    enabled: Boolean(serverId) && enabled,
  });
}

/** True only when the real `main` branch record carries protection. */
export function useMainBranchProtection(serverId: string, enabled = true): boolean {
  const branchesQuery = useVersioningBranches(serverId, enabled);
  const branches = Array.isArray(branchesQuery.data) ? branchesQuery.data : [];
  return branches.find((b) => b.name === "main")?.is_protected === true;
}

export function useVersioningLiveChanges(
  serverId: string,
  branchName: string,
  enabled = true,
) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const isMainProtected = useMainBranchProtection(
    serverId,
    enabled && Boolean(serverId && branchName === "main"),
  );
  const scanMain = branchName === "main" && !isMainProtected;
  return useQuery({
    queryKey: queryKeys.versioning.liveChanges(serverId, branchName),
    queryFn: () =>
      typeof api.getLiveChanges === "function"
        ? api.getLiveChanges(serverId, branchName)
        : Promise.resolve({ changes: [], auto_commit: null }),
    enabled:
      Boolean(serverId && branchName && (branchName !== "main" || scanMain)) &&
      enabled,
  });
}

export function useVersioningDataTemplates(serverId: string, enabled = true) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.dataTemplates(serverId),
    queryFn: () =>
      typeof api.listDataTemplates === "function"
        ? api.listDataTemplates(serverId)
        : Promise.resolve([]),
    enabled: Boolean(serverId) && enabled,
  });
}

export function useBranchRuntimeQuery(
  serverId: string,
  branchName: string,
  enabled = true,
) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.branchRuntime(serverId, branchName),
    queryFn: () =>
      typeof api.getBranchRuntime === "function"
        ? api.getBranchRuntime(serverId, branchName)
        : Promise.resolve(null),
    enabled: Boolean(serverId && branchName && branchName !== "main") && enabled,
    refetchInterval: ({ state }) =>
      ["starting", "running"].includes(state.data?.runtime_status ?? "") ? 2500 : 10_000,
  });
}

export function useGitHubStatusQuery(serverId: string, enabled = true) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: queryKeys.versioning.githubStatus(serverId),
    queryFn: () =>
      typeof api.getGitHubStatus === "function"
        ? api.getGitHubStatus(serverId)
        : Promise.resolve(null),
    enabled: Boolean(serverId) && enabled,
  });
}

export function useVersioningMutations(serverId: string) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const qc = useQueryClient();

  const createBranch = useMutation({
    mutationFn: (body: CreateBranchRequest) =>
      api.createServerBranch(serverId, body),
    onSuccess: async () => {
      await invalidateVersioningScope(qc, serverId);
    },
  });

  const archiveBranch = useMutation({
    mutationFn: (branchName: string) => api.archiveBranch(serverId, branchName),
    onSuccess: async (_d, branchName) => {
      await invalidateVersioningScope(qc, serverId, branchName);
    },
  });

  const deleteBranch = useMutation({
    mutationFn: (input: string | { branchName: string; force?: boolean }) => {
      const branchName = typeof input === "string" ? input : input.branchName;
      const force = typeof input === "string" ? false : Boolean(input.force);
      return force
        ? api.deleteServerBranch(serverId, branchName, { force: true })
        : api.deleteServerBranch(serverId, branchName);
    },
    onSuccess: async (_d, input) => {
      const branchName = typeof input === "string" ? input : input.branchName;
      await invalidateVersioningScope(qc, serverId, branchName);
    },
  });

  const createCommit = useMutation({
    mutationFn: (body: CreateCommitRequest) =>
      api.createServerCommit(serverId, body),
    onSuccess: async (_d, body) => {
      await invalidateVersioningScope(qc, serverId, body.branch_name);
    },
  });

  const refreshServer = useMutation({
    mutationFn: (body: RefreshServerRequest) =>
      api.refreshServer(serverId, body),
    onSuccess: async () => {
      await invalidateVersioningScope(qc, serverId);
    },
  });

  const rollbackRefresh = useMutation({
    mutationFn: (body?: RollbackRefreshRequest) =>
      api.rollbackRefresh(serverId, body),
    onSuccess: async () => {
      await invalidateVersioningScope(qc, serverId);
    },
  });

  const confirmUpgrade = useMutation({
    mutationFn: (body?: ConfirmUpgradeRequest) =>
      api.confirmUpgrade(serverId, body),
    onSuccess: async () => {
      await invalidateVersioningScope(qc, serverId);
    },
  });

  const releasePins = useMutation({
    mutationFn: (body?: ConfirmUpgradeRequest) =>
      api.releaseRefreshPins(serverId, body),
    onSuccess: async () => {
      await invalidateVersioningScope(qc, serverId);
    },
  });

  const destroyBranch = useMutation({
    mutationFn: (branchName: string) =>
      api.destroyBranchRun(serverId, branchName),
    onSuccess: async (_d, branchName) => {
      await invalidateVersioningScope(qc, serverId, branchName);
    },
  });

  const updateSettings = useMutation({
    mutationFn: (body: VersioningSettingsRequest) =>
      api.updateVersioningSettings(serverId, body),
    onSuccess: async () => {
      await qc.invalidateQueries({
        queryKey: queryKeys.versioning.settings(serverId),
      });
      await qc.invalidateQueries({
        queryKey: queryKeys.versioning.refresh(serverId),
      });
    },
  });

  return {
    createBranch,
    archiveBranch,
    deleteBranch,
    createCommit,
    refreshServer,
    rollbackRefresh,
    confirmUpgrade,
    releasePins,
    destroyBranch,
    updateSettings,
  };
}
