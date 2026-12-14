import { useMutation, useQueryClient } from "@tanstack/react-query";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import type { ConvertToSimpleRequest } from "@/types";
import type { EditSelection } from "@/server_manager/types/editPreview";

function useApi() {
  return createAuthenticatedApi();
}

export function useConvertToAdvanced() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ serverId, selection }: { serverId: string; selection: EditSelection }) =>
      api.convertToAdvanced(serverId, { edit_selection: selection }),
    onSuccess: (_data, { serverId }) => {
      qc.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) });
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
      qc.invalidateQueries({ queryKey: queryKeys.backups.all });
    },
  });
}

export function useConvertToSimple() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ serverId, body }: { serverId: string; body: ConvertToSimpleRequest }) =>
      api.convertToSimple(serverId, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.servers.all });
    },
  });
}
