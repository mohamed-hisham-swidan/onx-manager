import { useMemo } from "react";
import { useOperationStore } from "../stores/operationStore";
import type { OperationDetail, OperationStatus } from "../types";

export const ACTIVE_OPERATION_STATUSES = new Set<OperationStatus>([
  "QUEUED",
  "PREPARING",
  "RUNNING",
  "CANCEL_REQUESTED",
]);

export const TERMINAL_OPERATION_STATUSES = new Set<OperationStatus>([
  "COMPLETED",
  "FAILED",
  "CANCELLED",
  "TIMED_OUT",
]);

export const SERVER_LIFECYCLE_LOCK_TYPES = new Set<string>([
  "MODPACK_INSTALL",
  "SERVER_UPGRADE",
  "LIVE_REFRESH",
  "ROLLBACK",
  "ROLLBACK_UPGRADE",
  "BACKUP_RESTORE",
  "UPDATE_SERVER",
  "PREPARE_UPGRADE_TEST",
]);

export function isOperationActiveStatus(status: OperationStatus | string | undefined): boolean {
  return Boolean(status && ACTIVE_OPERATION_STATUSES.has(status as OperationStatus));
}

export function isOperationTerminalStatus(status: OperationStatus | string | undefined): boolean {
  return Boolean(status && TERMINAL_OPERATION_STATUSES.has(status as OperationStatus));
}

export function formatLifecycleLockLabel(type: string | undefined): string {
  switch (type) {
    case "MODPACK_INSTALL":
      return "Installing Modpack…";
    case "SERVER_UPGRADE":
      return "Updating Version…";
    case "LIVE_REFRESH":
      return "Refreshing Server…";
    case "ROLLBACK":
    case "ROLLBACK_UPGRADE":
      return "Rolling Back…";
    case "BACKUP_RESTORE":
      return "Restoring Backup…";
    case "PREPARE_UPGRADE_TEST":
      return "Preparing Test…";
    case "UPDATE_SERVER":
      return "Updating Server…";
    default:
      return "Operation Running…";
  }
}

export interface ServerActiveOperationState {
  activeOperation: OperationDetail | null;
  isServerLocked: boolean;
  lockLabel: string | null;
}

/**
 * Reads hydrated `useOperationStore` state to determine whether a lifecycle
 * mutation is currently active for `serverId`.
 */
export function useServerActiveOperation(
  serverId: string | undefined | null,
): ServerActiveOperationState {
  const operations = useOperationStore((s) => s.operations);

  return useMemo(() => {
    if (!serverId) {
      return { activeOperation: null, isServerLocked: false, lockLabel: null };
    }
    const activeOperation =
      Object.values(operations).find(
        (op) =>
          op.target_type === "server" &&
          op.target_id === serverId &&
          isOperationActiveStatus(op.status) &&
          SERVER_LIFECYCLE_LOCK_TYPES.has(op.type),
      ) ?? null;

    return {
      activeOperation,
      isServerLocked: Boolean(activeOperation),
      lockLabel: activeOperation ? formatLifecycleLockLabel(activeOperation.type) : null,
    };
  }, [operations, serverId]);
}
