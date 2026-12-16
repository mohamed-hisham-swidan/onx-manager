import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useOperationPoller } from "@/operations/hooks/useOperationPoller";
import { useOperationStore } from "@/operations/stores/operationStore";
import { isOperationTerminalStatus } from "@/operations/types";
import { operationFailureReason } from "@/operations/failureReason";
import { createAuthenticatedApi } from "@/services/api";
import { queryKeys } from "@/services/queryClient";
import type { RefreshServerRequest } from "@/server_manager/types";
import { DeployLiveModal } from "./VersioningModals";

interface Props {
  serverId: string;
  serverRunning: boolean;
  onClose: () => void;
}

export function ConflictResolutionModal({ serverId, serverRunning, onClose }: Props) {
  const client = useQueryClient();
  const [operationId, setOperationId] = useState<string>();
  const operation = useOperationStore((s) => operationId ? s.operations[operationId] : undefined);
  const disconnected = useOperationStore((s) => operationId && s.loadErrors[operationId]);
  const finished = isOperationTerminalStatus(operation?.status);
  useOperationPoller(operationId, !finished);
  const submit = useMutation({
    mutationFn: (body: RefreshServerRequest) => createAuthenticatedApi().refreshServer(serverId, body),
  });

  const handled = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!finished || handled.current === operationId) return;
    handled.current = operationId;
    void client.invalidateQueries({ queryKey: queryKeys.versioning.refresh(serverId) });
    void client.invalidateQueries({ queryKey: queryKeys.versioning.branches(serverId) });
    void client.invalidateQueries({ queryKey: queryKeys.servers.detail(serverId) });
    if (operation?.status === "COMPLETED") onClose();
  }, [client, finished, operationId, operation?.status, serverId, onClose]);

  return (
    <DeployLiveModal
      isOpen
      conflictMode
      serverId={serverId}
      serverRunning={serverRunning}
      isPending={submit.isPending || Boolean(operationId && !finished)}
      trackingOperation={Boolean(operationId && !finished)}
      operationError={disconnected
        ? "Waiting for a connection. Check progress in the Operation Inbox."
        : finished && operation && operation.status !== "COMPLETED"
          ? operationFailureReason(operation)
          : undefined}
      onConfirm={async (selection, target, verify, options) => {
        setOperationId(undefined);
        const result = await submit.mutateAsync({
          edit_selection: selection,
          target_main_sha: target,
          run_health_gate: verify,
          background: true,
          start_after_apply: options.startAfterApply,
        });
        if (!result.operation_id) throw new Error(result.error || "The server did not confirm the changes. Check the Operation Inbox.");
        setOperationId(result.operation_id);
      }}
      onClose={onClose}
    />
  );
}
