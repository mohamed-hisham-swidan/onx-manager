import React, { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";
import {
  WINDOWS_DEFERRED_MESSAGE,
  WindowsDeferredHint,
} from "@/components/ui/WindowsDeferredHint";
import { useDeploymentProfile } from "@/hooks/useDeploymentProfile";
import { ApiError, createAuthenticatedApi } from "@/services/api";
import { invalidateServerMutationQueries, queryClient } from "@/services/queryClient";
import type { ModpackInstallRequest } from "@/server_manager/types";
import { useOperationStore } from "../stores/operationStore";
import { useOperationPoller } from "../hooks/useOperationPoller";
import { OperationStepper } from "./OperationStepper";
import { OperationFailure } from "./OperationFailure";
import { OperationLogs } from "./OperationLogs";
import { isOperationTerminalStatus, type OperationStatus } from "../types";
import { getOperationKindLabel } from "../hooks/useServerActiveOperation";
import { formatOperationTypeLabel } from "../operationLabels";
import type { OperationLogLine } from "../stores/operationStore";

const EMPTY_LOGS: OperationLogLine[] = [];

export interface OperationDetailsModalProps {
  operationId: string | null;
  onClose?: () => void;
  onCancel?: (operationId: string) => Promise<void>;
  onRetry?: (operationId: string) => Promise<void>;
}

function getStatusBadgeClass(status: OperationStatus): string {
  switch (status) {
    case "COMPLETED":
      return "bg-status-success-bg text-status-success border border-status-success-border";
    case "RUNNING":
    case "PREPARING":
      return "bg-status-info-bg text-status-info border border-status-info-border";
    case "QUEUED":
      return "bg-surface-muted text-text-secondary border border-border-subtle";
    case "CANCEL_REQUESTED":
    case "CANCELLED":
      return "bg-status-warning-bg text-status-warning border border-status-warning-border";
    case "FAILED":
    case "TIMED_OUT":
      return "bg-status-danger-bg text-status-danger border border-status-danger-border";
    default:
      return "bg-surface-muted text-text-secondary border border-border-subtle";
  }
}

export const OperationDetailsModal: React.FC<OperationDetailsModalProps> = ({
  operationId,
  onClose,
  onCancel,
  onRetry,
}) => {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const { isWindowsDeferred } = useDeploymentProfile();
  const storeOp = useOperationStore((state) =>
    operationId ? state.operations[operationId] : undefined
  );
  const loadFailed = useOperationStore((state) => Boolean(operationId && state.loadErrors[operationId]));
  const logs = useOperationStore((state) =>
    operationId && state.logs[operationId] ? state.logs[operationId] : EMPTY_LOGS
  );
  const closeDetails = useOperationStore((state) => state.closeDetails);
  const setOperation = useOperationStore((state) => state.setOperation);
  const dismissOperation = useOperationStore((state) => state.dismissOperation);

  const [isCancelling, setIsCancelling] = useState(false);
  const [isRetrying, setIsRetrying] = useState(false);
  const [retryError, setRetryError] = useState<{ operationId: string; message: string } | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const prevStatusRef = useRef<OperationStatus | undefined>(undefined);

  const isOpen = Boolean(operationId);
  const opStatus = storeOp?.status;
  const isTerminal = isOperationTerminalStatus(opStatus);

  const retryLoad = useOperationPoller(operationId, Boolean(operationId) && !isTerminal);

  useEffect(() => {
    if (!operationId || isTerminal) return;
    const tick = window.setInterval(() => {
      setNowMs(Date.now());
    }, 250);
    return () => {
      window.clearInterval(tick);
    };
  }, [operationId, isTerminal]);

  useEffect(() => {
    const prev = prevStatusRef.current;
    prevStatusRef.current = opStatus;
    if (!opStatus || !isTerminal) return;
    if (prev === opStatus) return;

    const targetId = storeOp?.target_type === "server" ? storeOp.target_id : null;
    if (targetId) {
      const opBranch =
        typeof storeOp?.metadata?.branch === "string" ? storeOp.metadata.branch : undefined;
      void invalidateServerMutationQueries(queryClient, targetId, opBranch);
    } else {
      void queryClient.invalidateQueries({ queryKey: ["servers"] });
      void queryClient.invalidateQueries({ queryKey: ["operations", "list"] });
    }
  }, [opStatus, isTerminal, storeOp?.target_type, storeOp?.target_id, storeOp?.metadata?.branch]);

  const handleClose = useCallback(() => {
    if (onClose) onClose();
    closeDetails();
  }, [onClose, closeDetails]);

  if (!operationId) {
    return null;
  }

  const handleCancel = async () => {
    if (isCancelling) return;
    setIsCancelling(true);
    try {
      if (onCancel) {
        await onCancel(operationId);
      } else if (typeof api.cancelOperation === "function") {
        const updated = await api.cancelOperation(operationId);
        if (updated) {
          setOperation(updated);
        }
      }
    } catch {
      // Errors surface via polling / status refresh
    } finally {
      setIsCancelling(false);
    }
  };

  const isRetryWindowsDeferred = isWindowsDeferred && storeOp?.type === "MODPACK_INSTALL";

  const handleRetry = async () => {
    if (!onRetry || isRetrying || !storeOp || isRetryWindowsDeferred) return;
    setIsRetrying(true);
    setRetryError(null);
    try {
      const stagedPackId = storeOp.metadata?.staged_pack_id;
      if (storeOp.type === "MODPACK_INSTALL" && storeOp.target_id && typeof stagedPackId === "string") {
        const saved = storeOp.metadata?.install_request as ModpackInstallRequest | undefined;
        const branch = typeof storeOp.metadata?.branch === "string" ? storeOp.metadata.branch : undefined;
        const result = await api.installModpack(storeOp.target_id, {
          branch,
          ...saved,
          staged_pack_id: stagedPackId,
          async_mode: true,
        });
        const store = useOperationStore.getState();
        store.dismissOperation(operationId);
        if (result.operation_id) store.openDetails(result.operation_id);
      } else {
        await onRetry(operationId);
        dismissOperation(operationId);
      }
    } catch (error) {
      setRetryError({
        operationId,
        message: error instanceof ApiError ? error.message : "Could not retry this operation. Try again.",
      });
    } finally {
      setIsRetrying(false);
    }
  };

  const isCancelRequested = storeOp?.status === "CANCEL_REQUESTED";

  let effectiveOpElapsedMs = storeOp?.elapsed_ms ?? 0;
  if (storeOp && !isTerminal && storeOp.started_at) {
    const startedMs = Date.parse(storeOp.started_at);
    if (!Number.isNaN(startedMs)) {
      effectiveOpElapsedMs = Math.max(effectiveOpElapsedMs, nowMs - startedMs);
    }
  }

  const footer = storeOp && !isTerminal ? (
    <button
      type="button"
      onClick={handleCancel}
      disabled={isCancelling || isCancelRequested}
      data-testid="operation-cancel-button"
      className="w-full rounded-md bg-status-danger-bg px-3 py-2 text-sm font-semibold text-status-danger border border-status-danger-border hover:opacity-90 disabled:opacity-50"
    >
      {isCancelRequested || isCancelling
        ? "Cancelling Operation..."
        : "Cancel Operation"}
    </button>
  ) : isTerminal ? (
    <div className="flex justify-end">
      <button type="button" disabled={isRetrying} onClick={() => {
        dismissOperation(operationId);
        onClose?.();
        closeDetails();
      }} className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-xs font-medium text-text-muted hover:bg-surface-muted hover:text-text-primary">
        <Icon name="x" size={14} />
        Dismiss operation
      </button>
    </div>
  ) : undefined;

  return (
    <Modal
      open={isOpen}
      onClose={handleClose}
      size="xl"
      closeButtonAriaLabel="Close operation details"
      title={
        <span className="inline-flex flex-wrap items-center gap-2">
          <span>
            {storeOp
              ? (getOperationKindLabel(storeOp.metadata) ?? formatOperationTypeLabel(storeOp.type))
              : "Operation"}
          </span>
          <span
            data-testid="operation-status-badge"
            className={`inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium ${
              storeOp
                ? getStatusBadgeClass(storeOp.status)
                : "bg-surface-muted text-text-secondary border border-border-subtle"
            }`}
          >
            {storeOp?.status ?? (loadFailed ? "UNAVAILABLE" : "LOADING")}
          </span>
        </span>
      }
      footer={footer}
    >
      <div data-testid="operation-details-modal" className="space-y-5">
        {loadFailed && (
          <div role="alert" className="notice-warning flex items-center justify-between gap-2">
            <p>{storeOp ? "Could not refresh. Showing last known operation state." : "Could not load operation state."}</p>
            <button type="button" onClick={retryLoad} className="mt-2 font-semibold underline">
              Retry loading status
            </button>
          </div>
        )}
        {!storeOp ? (
          !loadFailed && (
            <div role="status" className="rounded-lg bg-surface-muted p-4 text-xs text-text-secondary">
              Loading live operation state…
            </div>
          )
        ) : (
          <>
            <div className="flex items-center justify-between gap-2 rounded-lg bg-surface-muted p-3 text-xs">
              <details className="min-w-0 text-text-muted">
                <summary className="cursor-pointer font-medium text-text-secondary">Technical details</summary>
                <div className="mt-2 break-all font-mono">ID: {operationId}</div>
                <span className="break-all font-mono">
                  {storeOp.target_type}:{storeOp.target_id || "global"}
                </span>
                {storeOp.failure_code && (
                  <div className="mt-1">
                    <span data-testid="failure-code-badge">{storeOp.failure_code}</span>
                    {storeOp.current_step_id && <span> · Step: {storeOp.current_step_id}</span>}
                  </div>
                )}
              </details>
              <div className="shrink-0">
                <span className="text-text-muted">Elapsed: </span>
                <span className="font-medium text-text-primary font-mono">
                  {(effectiveOpElapsedMs / 1000).toFixed(1)}s
                </span>
              </div>
            </div>

            <div>
              <h4 className="text-xs font-semibold uppercase tracking-wider text-text-muted mb-3">
                Execution Steps
              </h4>
              <OperationStepper
                steps={storeOp.steps}
                currentStepId={storeOp.current_step_id}
                nowMs={isTerminal ? undefined : nowMs}
                operationStatus={storeOp.status}
              />
            </div>

            {(storeOp.status === "FAILED" || storeOp.status === "TIMED_OUT") && (
              <OperationFailure
                failureCode={storeOp.failure_code}
                errorMessage={storeOp.error_message}
                targetId={storeOp.target_id}
                onClose={handleClose}
                onRetry={onRetry ? handleRetry : undefined}
                isRetrying={isRetrying}
                retryDisabled={isRetryWindowsDeferred}
                retryDisabledTitle={isRetryWindowsDeferred ? WINDOWS_DEFERRED_MESSAGE : undefined}
                retryHint={
                  isRetryWindowsDeferred ? (
                    <WindowsDeferredHint
                      feature="Modpack installation"
                      align="left"
                      testId="operation-retry-windows-hint"
                    />
                  ) : undefined
                }
              />
            )}
            {retryError?.operationId === operationId && (
              <p role="alert" className="text-sm text-status-danger">{retryError.message}</p>
            )}

            <div>
              <h4 className="text-xs font-semibold uppercase tracking-wider text-text-muted mb-2">
                Operation Output
              </h4>
              <OperationLogs logs={logs} />
            </div>
          </>
        )}
      </div>
    </Modal>
  );
};
