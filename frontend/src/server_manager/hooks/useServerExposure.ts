import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi, ApiError } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import { notice } from "@/server_manager/utils/notice";
import { toast } from "@/stores/toastStore";
import type {
  ServerExposureResponse,
  ServerExposureUpdateRequest,
  ServerExposureStateUpdateRequest,
  TargetCreateRequest,
  RegisteredPortResponse,
  RegisteredPortCreateRequest,
  AgentStatusResponse,
} from "@/types";
import { SERVICE_METADATA } from "@/types";

export interface UseServerExposureOptions {
  /** Whether to also poll host agent status & registered ports (defaults true; disable on Console to avoid 403/extra polls). */
  includeAgentAndPorts?: boolean;
  /** Whether exposure queries are enabled (defaults true). */
  enabled?: boolean;
  /** Whether playit.gg is currently selected or claim flow is active in UI (polls agent even while saved method is still "none"). */
  isPlayitSelected?: boolean;
}

export function useServerExposure(
  serverId: string,
  branch?: string,
  options?: UseServerExposureOptions,
) {
  const api = createAuthenticatedApi();
  const queryClient = useQueryClient();
  const includeAgentAndPorts = options?.includeAgentAndPorts ?? true;
  const isQueryEnabled =
    Boolean(serverId) &&
    (options?.enabled ?? true) &&
    typeof api?.getServerExposure === "function";

  // 1. Server Exposure Query with Adaptive Polling (Spec §5.1)
  const serverExposureQuery = useQuery<ServerExposureResponse>({
    queryKey: queryKeys.exposure.server(serverId, branch),
    queryFn: async () => {
      try {
        return await api.getServerExposure(serverId, branch);
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) {
          return {
            server_id: serverId,
            branch_name: branch || "main",
            method: "none",
            desired_state: "DISABLED",
            aggregate_status: "DISABLED",
            error_code: null,
            error_message: null,
            cloudflare_tunnel_id: null,
            has_cloudflare_credentials: false,
            targets: [],
          };
        }
        throw err;
      }
    },
    enabled: isQueryEnabled,
    staleTime: 5_000,
    refetchInterval: (query) => {
      const status = query.state.data?.aggregate_status;
      const desiredState = query.state.data?.desired_state;

      if (!status) return 10_000;
      // Fast polling during active asynchronous state transitions (2,500ms)
      if (["STARTING", "CLAIM_REQUIRED", "STOPPING"].includes(status)) {
        return 2_500;
      }
      // Disable background polling when completely disabled or stopped
      if (desiredState === "DISABLED" || status === "STOPPED" || status === "DISABLED") {
        return false;
      }
      // Steady-state health poll for ACTIVE / DEGRADED / ERROR / RECLAIM_REQUIRED (10,000ms)
      return 10_000;
    },
  });

  // 2. Host Agent Status Query (Spec §5.1)
  const isPlayitActive =
    (serverExposureQuery.data?.method === "playit" &&
      serverExposureQuery.data?.desired_state === "ENABLED") ||
    Boolean(options?.isPlayitSelected);

  const agentStatusQuery = useQuery<AgentStatusResponse>({
    queryKey: queryKeys.exposure.agent(),
    queryFn: () => api.getAgentStatus(),
    enabled: isQueryEnabled && includeAgentAndPorts,
    staleTime: 5_000,
    refetchInterval: (query) => {
      const claimActive = query.state.data?.claim_active;
      const claimed = query.state.data?.claimed;
      if (!isPlayitActive && !claimActive) return false;
      if (claimActive || !claimed) return 2_500; // Poll fast while waiting for claim authorization
      return 10_000;
    },
  });

  // 3. Registered Ports Query
  const portsQuery = useQuery<RegisteredPortResponse[]>({
    queryKey: queryKeys.exposure.ports(serverId),
    queryFn: () => api.listServerPorts(serverId),
    enabled: isQueryEnabled && includeAgentAndPorts,
    staleTime: 10_000,
  });

  // 4. Mutations
  // A key change detaches the observer instead of replacing a pending request's callbacks.
  const routeKey = queryKeys.exposure.server(serverId, branch);
  const routeCallbacks = {
    mutationKey: routeKey,
    onSuccess: (updated: ServerExposureResponse) => {
      queryClient.setQueryData(queryKeys.exposure.server(updated.server_id, updated.branch_name ?? branch), updated);
      if (updated.error_code === "EXPOSURE_TEARDOWN_PENDING" ||
          updated.targets.some((t) => t.error_code === "EXPOSURE_TEARDOWN_PENDING")) {
        toast("info", "Removal pending", "Retry removal in a moment.");
      } else if (updated.aggregate_status === "ERROR") {
        toast("error", "Route unavailable", "See Connection Status for details.");
      } else if (["CLAIM_REQUIRED", "RECLAIM_REQUIRED"].includes(updated.aggregate_status)) {
        toast("info", "Authorization needed", "Reconnect the provider to continue.");
      } else if (updated.pending_start || updated.aggregate_status === "PENDING_START") {
        toast("success", "Exposure Saved", "Saved — tunnel will activate automatically when this server starts.");
      } else if (updated.aggregate_status === "STARTING") {
        toast("info", "Exposure Starting", "Waiting for a public address.");
      } else {
        toast("success", updated.desired_state === "ENABLED" ? "Exposure enabled" : "Exposure disabled");
      }
    },
    onError: (error: Error) => {
      toast("error", "Route not updated", error instanceof ApiError && error.status === 409
        ? "Retry removal before changing methods." : "Check the route settings and try again.");
    },
    // A rejected switch may already have committed the old route's removal.
    onSettled: async () => {
      await Promise.all([routeKey, queryKeys.exposure.agent(), queryKeys.servers.list()].map(
        (queryKey) => queryClient.invalidateQueries({ queryKey }),
      ));
    },
  };
  const setExposureMutation = useMutation({
    mutationFn: (body: ServerExposureUpdateRequest) => api.setServerExposure(serverId, body, branch),
    ...routeCallbacks,
  });
  const setExposureStateMutation = useMutation({
    mutationFn: (body: ServerExposureStateUpdateRequest) => api.setServerExposureState(serverId, body, branch),
    ...routeCallbacks,
  });

  const removeExposureMutation = useMutation({
    mutationKey: routeKey,
    mutationFn: () => api.removeServerExposure(serverId, branch),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.server(serverId, branch) });
      toast("success", "Exposure Removed", "Server network exposure has been cleared.");
    },
    onError: () => {
      toast("error", "Removal Failed", "Failed to remove exposure.");
    },
  });

  const createTargetMutation = useMutation({
    mutationKey: routeKey,
    mutationFn: async (body: TargetCreateRequest) => {
      if (body.service_type !== "java") {
        try {
          await api.registerServerPort(serverId, {
            service_type: body.service_type,
            protocol: body.protocol ?? SERVICE_METADATA[body.service_type].defaultProtocol,
            port: body.local_port ?? SERVICE_METADATA[body.service_type].defaultPort,
            name: `${body.service_type.toUpperCase()} Port`,
          });
        } catch (err) {
          if (!(err instanceof ApiError && err.status === 409)) {
            throw err;
          }
        }
      }
      return api.createExposureTarget(serverId, body, branch);
    },
    onSuccess: (newTarget) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.server(serverId, branch) });
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.targets(serverId, branch) });
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.ports(serverId) });
      toast("success", "Target Added", `Companion target '${newTarget.service_type}' created.`);
    },
    onError: (error: Error) => {
      toast("error", "Target Creation Failed", notice(error, "Check the service port and try again."));
    },
  });

  const updateTargetAddressMutation = useMutation({
    mutationKey: routeKey,
    mutationFn: ({ targetId, publicAddress }: { targetId: string; publicAddress: string }) =>
      api.updateExposureTarget(serverId, targetId, { public_address: publicAddress }, branch),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.server(serverId, branch) });
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.targets(serverId, branch) });
      toast("success", "Address Updated", "Public address saved successfully.");
    },
    onError: () => {
      toast("error", "Update Failed", "Failed to update public address.");
    },
  });

  const deleteTargetMutation = useMutation({
    mutationKey: routeKey,
    mutationFn: (targetId: string) => api.deleteExposureTarget(serverId, targetId, branch),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.server(serverId, branch) });
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.targets(serverId, branch) });
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.ports(serverId) });
      toast("success", "Target Removed", "Companion target removed successfully.");
    },
    onError: () => {
      toast("error", "Deletion Failed", "Failed to delete target.");
    },
  });

  const registerPortMutation = useMutation({
    mutationKey: routeKey,
    mutationFn: (body: RegisteredPortCreateRequest) => api.registerServerPort(serverId, body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.ports(serverId) });
      toast("success", "Port Registered", "Companion port registered successfully.");
    },
    onError: () => {
      toast("error", "Registration Failed", "Failed to register port.");
    },
  });

  const deletePortMutation = useMutation({
    mutationKey: routeKey,
    mutationFn: (portId: string) => api.deleteServerPort(serverId, portId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.exposure.ports(serverId) });
      queryClient.invalidateQueries({ queryKey: routeKey });
      toast("success", "Port Deleted", "Registered port removed successfully.");
    },
    onError: () => {
      toast("error", "Deletion Failed", "Failed to delete port.");
    },
  });

  const exposure = serverExposureQuery.data;
  const isEnabled = exposure?.desired_state === "ENABLED";
  const status = exposure?.aggregate_status;

  return {
    exposure,
    isLoading: serverExposureQuery.isLoading,
    isError: serverExposureQuery.isError,
    error: serverExposureQuery.error,
    refetch: serverExposureQuery.refetch,

    agent: agentStatusQuery.data,
    isLoadingAgent: agentStatusQuery.isLoading,
    refetchAgent: agentStatusQuery.refetch,

    ports: portsQuery.data || [],
    isLoadingPorts: portsQuery.isLoading,
    refetchPorts: portsQuery.refetch,

    // Mutation triggers
    setExposure: setExposureMutation.mutate,
    setExposureAsync: setExposureMutation.mutateAsync,
    isSettingExposure: setExposureMutation.isPending,
    applyingMethod: setExposureMutation.isPending && setExposureMutation.variables?.desired_state === "ENABLED"
      ? setExposureMutation.variables.method : null,

    setExposureState: setExposureStateMutation.mutate,
    setExposureStateAsync: setExposureStateMutation.mutateAsync,
    isSettingExposureState: setExposureStateMutation.isPending,

    removeExposure: removeExposureMutation.mutate,
    isRemovingExposure: removeExposureMutation.isPending,

    createTarget: createTargetMutation.mutate,
    createTargetAsync: createTargetMutation.mutateAsync,
    isCreatingTarget: createTargetMutation.isPending,

    updateTargetAddress: updateTargetAddressMutation.mutate,
    updateTargetAddressAsync: updateTargetAddressMutation.mutateAsync,
    isUpdatingTargetAddress: updateTargetAddressMutation.isPending,

    deleteTarget: deleteTargetMutation.mutate,
    deleteTargetAsync: deleteTargetMutation.mutateAsync,
    isDeletingTarget: deleteTargetMutation.isPending,

    registerPort: registerPortMutation.mutate,
    isRegisteringPort: registerPortMutation.isPending,

    deletePort: deletePortMutation.mutate,
    isDeletingPort: deletePortMutation.isPending,

    // Derived States
    isExposed: isEnabled && status === "ACTIVE",
    isStarting: status === "STARTING",
    isStopping: status === "STOPPING",
    isDegraded: status === "DEGRADED",
    hasError: status === "ERROR" || Boolean(exposure?.error_code),
    isClaimRequired:
      status === "CLAIM_REQUIRED" ||
      (exposure?.method === "playit" && isEnabled && !agentStatusQuery.data?.claimed),
    isReclaimRequired: status === "RECLAIM_REQUIRED",
  };
}
