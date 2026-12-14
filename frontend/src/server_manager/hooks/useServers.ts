import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import type {
  DeleteServerArtifacts,
  ServerCreateRequest,
  ServerDetailResponse,
  ServerResponse,
  ServerUpdateRequest,
} from "@/server_manager/types";
import { useIsChannelDegraded, useWSStore } from "@/stores/wsStore";

function useApi() {
  return createAuthenticatedApi();
}

export function useServersList() {
  const api = useApi();
  const isWsConnected = useWSStore((s) => s.connected);
  const isServerChannelDegraded = useIsChannelDegraded("server:*");
  return useQuery({
    queryKey: queryKeys.servers.list(),
    queryFn: () => api.listServers(),
    refetchInterval: isWsConnected && !isServerChannelDegraded ? false : 5000,
  });
}

export function useCreateServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ServerCreateRequest) => api.createServer(body),
    onSuccess: () => qc.invalidateQueries({ queryKey: queryKeys.servers.all }),
  });
}

const inFlightServerDeletes = new Map<string, Promise<void>>();

export function useDeleteServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ serverId, artifacts }: { serverId: string; artifacts: DeleteServerArtifacts }) => {
      const existing = inFlightServerDeletes.get(serverId);
      if (existing) {
        return existing;
      }
      const req = api.deleteServer(serverId, artifacts).finally(() => {
        inFlightServerDeletes.delete(serverId);
      });
      inFlightServerDeletes.set(serverId, req);
      return req;
    },
    onSuccess: (_data, { serverId }) => {
      qc.setQueryData<Array<{ server_id: string }> | undefined>(
        queryKeys.servers.list(),
        (old) => (Array.isArray(old) ? old.filter((s) => s.server_id !== serverId) : old),
      );
      qc.removeQueries({ queryKey: queryKeys.servers.detail(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.servers.list() });
      qc.invalidateQueries({ queryKey: queryKeys.health.dashboard() });
    },
  });
}

export function useStartServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (target: string | { serverId: string; lastCommit: true }) =>
      typeof target === "string" ? api.startServer(target) : api.startServer(target.serverId, true),
    onSuccess: (_data, target) => {
      const serverId = typeof target === "string" ? target : target.serverId;
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
      qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.health.dashboard() });
    },
  });
}

export function useStopServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (serverId: string) => api.stopServer(serverId),
    onSuccess: (_data, serverId) => {
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
      qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.health.dashboard() });
    },
  });
}

export function useServerDetail(serverId: string, branch?: string) {
  const api = useApi();
  const isWsConnected = useWSStore((s) => s.connected);
  const isServerChannelDegraded = useIsChannelDegraded("server:*");
  return useQuery({
    queryKey: queryKeys.servers.detail(serverId, branch),
    queryFn: () => api.getServer(serverId, branch),
    enabled: !!serverId,
    refetchInterval: isWsConnected && !isServerChannelDegraded ? false : 5000,
  });
}

export function useServerRuntime(serverId: string, branch?: string) {
  const api = useApi();
  const isWsConnected = useWSStore((s) => s.connected);
  const isServerChannelDegraded = useIsChannelDegraded("server:*");
  const isBranch = Boolean(branch && branch !== "main");
  return useQuery({
    queryKey: [...queryKeys.servers.detail(serverId), "runtime", branch ?? "main"],
    queryFn: () => api.getServerRuntime(serverId, branch),
    enabled: !!serverId,
    refetchInterval: isBranch ? 10_000 : isWsConnected && !isServerChannelDegraded ? 60_000 : 10000,
  });
}

export function useRestartServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (target: string | { serverId: string; lastCommit: true }) =>
      typeof target === "string" ? api.restartServer(target) : api.restartServer(target.serverId, true),
    onSuccess: (_data, target) => {
      const serverId = typeof target === "string" ? target : target.serverId;
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
      qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.health.dashboard() });
    },
  });
}

export function useUpdateServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      serverId,
      body,
      branch,
    }: {
      serverId: string;
      body: ServerUpdateRequest;
      branch?: string;
    }) => api.updateServer(serverId, body, branch),
    onSuccess: (data, { serverId, body, branch }) => {
      const updatedServer = data as { name?: unknown } | undefined;
      const nextName =
        typeof updatedServer?.name === "string" && updatedServer.name.trim()
          ? updatedServer.name.trim()
          : typeof body.name === "string" && body.name.trim()
            ? body.name.trim()
            : undefined;
      if (nextName) {
        qc.setQueryData<Array<ServerResponse> | undefined>(
          queryKeys.servers.list(),
          (old) =>
            Array.isArray(old)
              ? old.map((s) => (s.server_id === serverId ? { ...s, name: nextName } : s))
              : old,
        );
        qc.setQueriesData<ServerDetailResponse | undefined>(
          { queryKey: ["servers", "detail", serverId] },
          (old) =>
            old && typeof old === "object" && "name" in old
              ? { ...old, name: nextName }
              : old,
        );
      }
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
      qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId, branch) });
      if (branch && branch !== "main") {
        qc.invalidateQueries({ queryKey: queryKeys.versioning.branchRuntime(serverId, branch) });
        qc.invalidateQueries({ queryKey: queryKeys.versioning.liveChanges(serverId, branch) });
      }
      qc.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.versioning.commits(serverId) });
    },
  });
}

export function useRetryProvisioningServer() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (serverId: string) => api.retryProvisioning(serverId),
    onSuccess: (_data, serverId) => {
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
      qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.health.dashboard() });
    },
  });
}