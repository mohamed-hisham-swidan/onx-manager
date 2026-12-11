import { useMemo } from "react";
import { useOperationStore } from "../stores/operationStore";
import type { OperationDetail, OperationStatus } from "../types";

export const ACTIVE_OPERATION_STATUSES = new Set<OperationStatus>([
  "QUEUED",
  "PREPARING",
  "RUNNING",
  "CANCEL_REQUESTED",
]);

// Operation types that lock lifecycle edits while running. Server power
// transitions (START_SERVER / STOP_SERVER / RESTART_SERVER) are deliberately
// excluded so Stop stays clickable while a start is in flight.
export const SERVER_LIFECYCLE_LOCK_TYPES = new Set<string>([
  "MODPACK_INSTALL",
  "SERVER_UPGRADE",
  "ROLLBACK_UPGRADE",
  "BACKUP_RESTORE",
  "UPDATE_SERVER",
  "PREPARE_UPGRADE_TEST",
  "MERGE_BRANCH",
  "CREATE_BRANCH",
]);

export const SERVER_LIFECYCLE_LOCK_KINDS = new Set<string>([
  "live_refresh",
  "live_rollback",
  "merge_branch",
  "create_branch",
]);

export function isOperationActiveStatus(status: OperationStatus | string | undefined): boolean {
  return Boolean(status && ACTIVE_OPERATION_STATUSES.has(status as OperationStatus));
}

export function getOperationKindLabel(
  metadata: Record<string, unknown> | null | undefined,
): string | null {
  const kind = metadata?.kind;
  if (kind === "live_refresh") return "Apply Changes";
  if (kind === "live_rollback") return "Undo Last Deploy";
  if (kind === "merge_branch") return "Merge Branch";
  if (kind === "create_branch") return "Create Branch";
  if (kind === "github_sync") return "GitHub Sync";
  return null;
}

export function isServerLifecycleLockOperation(op: OperationDetail): boolean {
  if (SERVER_LIFECYCLE_LOCK_TYPES.has(op.type)) return true;
  const kind = op.metadata?.kind;
  return typeof kind === "string" && SERVER_LIFECYCLE_LOCK_KINDS.has(kind);
}

export function formatLifecycleLockLabel(
  type: string | undefined,
  metadata?: Record<string, unknown> | string | null,
): string {
  const kind =
    typeof metadata === "string" ? metadata : metadata?.kind;
  if (kind === "live_refresh") return "Applying Changes…";
  if (kind === "live_rollback") return "Undo Last Deploy…";
  if (kind === "merge_branch") return "Merging Branch…";
  if (kind === "create_branch") return "Creating Branch…";
  switch (type) {
    case "MODPACK_INSTALL":
      return "Installing Modpack…";
    case "SERVER_UPGRADE":
      return "Updating Version…";
    case "ROLLBACK_UPGRADE":
      return "Rolling Back…";
    case "BACKUP_RESTORE":
      return "Restoring Backup…";
    case "PREPARE_UPGRADE_TEST":
      return "Preparing Test…";
    case "UPDATE_SERVER":
      return "Updating Server…";
    case "MERGE_BRANCH":
      return "Merging Branch…";
    case "CREATE_BRANCH":
      return "Creating Branch…";
    case "CREATE_DATA_TEMPLATE":
      return "Creating Data Template…";
    case "GITHUB_SYNC":
      return "Syncing GitHub…";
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
          isServerLifecycleLockOperation(op),
      ) ?? null;

    return {
      activeOperation,
      isServerLocked: Boolean(activeOperation),
      lockLabel: activeOperation
        ? formatLifecycleLockLabel(activeOperation.type, activeOperation.metadata)
        : null,
    };
  }, [operations, serverId]);
}
