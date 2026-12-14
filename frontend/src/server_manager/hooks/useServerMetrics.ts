import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { useWSStore } from "@/stores/wsStore";

function useApi() {
  return createAuthenticatedApi();
}

export const MAX_POINTS = 120;

export function useServerMetrics(serverId: string, branch?: string, active = true) {
  const api = useApi();
  const queryClient = useQueryClient();
  const isWsConnected = useWSStore((s) => s.connected);
  const branchName = branch && branch !== "main" ? branch : undefined;

  useEffect(() => {
    if (isWsConnected && serverId && !branchName) {
      queryClient.invalidateQueries({
        queryKey: queryKeys.monitoring.metrics(serverId),
      });
    }
  }, [isWsConnected, serverId, branchName, queryClient]);

  return useQuery({
    queryKey: queryKeys.monitoring.metrics(serverId, branchName),
    queryFn: () => branchName
      ? api.getMetrics(serverId, MAX_POINTS, "poll", branchName)
      : api.getMetrics(serverId, MAX_POINTS),
    refetchInterval: branchName ? (active ? 2500 : false) : isWsConnected ? false : 2000,
    refetchIntervalInBackground: false,
    enabled: !!serverId && (!branchName || active),
    staleTime: 1000,
  });
}
