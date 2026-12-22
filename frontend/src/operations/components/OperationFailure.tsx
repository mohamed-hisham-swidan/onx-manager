import React from "react";

export interface OperationFailureProps {
  failureCode: string | null;
  errorMessage: string | null;
  targetId?: string | null;
  onClose?: () => void;
  onRetry?: () => void;
  isRetrying?: boolean;
  retryDisabled?: boolean;
  retryDisabledTitle?: string;
  retryHint?: React.ReactNode;
}

export const OperationFailure: React.FC<OperationFailureProps> = ({
  failureCode,
  errorMessage,
  targetId,
  onClose,
  onRetry,
  isRetrying = false,
  retryDisabled = false,
  retryDisabledTitle,
  retryHint,
}) => {
  const conflict = failureCode === "LIVE_SYNC_CONFLICT";
  return (
    <div
      role="alert"
      data-testid="operation-failure-card"
      className={conflict ? "rounded-lg border border-border-subtle bg-surface-muted p-4" : "notice-danger"}
    >
      <div className="flex items-start gap-3">
        <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-status-danger-bg text-status-danger">
          <svg aria-hidden="true" className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z" />
          </svg>
        </span>
        <div className="flex-1 min-w-0">
          <h4 className="text-sm font-semibold text-text-primary">
            {conflict ? "Review changes before syncing" : "Operation failed"}
          </h4>
          <p
            data-testid="failure-error-message"
            className="mt-1 text-xs text-text-secondary break-words"
          >
            {errorMessage || "An unexpected error occurred during execution."}
          </p>

          {conflict && targetId && (
            <a
              href={`/servers/${encodeURIComponent(targetId)}/versioning?resolve=true`}
              onClick={onClose}
              className="mt-3 inline-flex rounded-md bg-accent-primary px-3 py-2 text-xs font-medium text-accent-contrast-text hover:bg-accent-hover"
            >
              Resolve Conflicts
            </a>
          )}
          {!conflict && onRetry && (
            <div className="mt-3 flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={onRetry}
                disabled={isRetrying || retryDisabled}
                title={retryDisabled ? retryDisabledTitle : undefined}
                data-testid="operation-retry-button"
                className="inline-flex items-center gap-1.5 rounded-md bg-status-danger px-3 py-1.5 text-xs font-medium text-accent-contrast-text shadow-sm hover:opacity-90 focus:outline-none focus:ring-2 focus:ring-border-focus focus:ring-offset-2 disabled:opacity-50"
              >
                {isRetrying ? "Retrying..." : "Retry Operation"}
              </button>
              {retryHint}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
