import React, { useEffect, useState } from "react";
import { isOperationTerminalStatus } from "../types";
import { TransferProgressBar } from "./TransferProgressBar";
import type {
  OperationArtifactProgress,
  OperationHealthCheckItem,
  OperationStatus,
  OperationStep,
  StepStatus,
} from "../types";

export interface OperationStepperProps {
  steps: OperationStep[];
  currentStepId?: string | null;
  nowMs?: number;
  operationStatus?: OperationStatus;
  serverMode?: string | null;
}

function formatStepName(stepId: string): string {
  return stepId
    .split("_")
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase())
    .join(" ");
}

function resolveStepLabel(step: OperationStep, serverMode?: string | null): string {
  if (step.step_id === "SWAP_LIVE_TREE") return "Switch to the staged server files";
  if (step.step_id === "FILTER_AND_RESCUE") return "Filter client mods and recover required dependencies";
  if (step.step_id === "HEALTH_GATE") {
    return "Boot Check";
  }
  if (step.step_id === "APPLY_AND_COMMIT") {
    if (serverMode === "simple") return "Apply Files";
    if (serverMode === "advanced") return "Apply & Commit";
    if (step.message_key === "Apply Files" || step.message_key === "Apply & Commit") {
      return step.message_key;
    }
    return "Apply & Commit";
  }
  return formatStepName(step.step_id);
}

function formatMb(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatSpeed(bps: number): string {
  if (!Number.isFinite(bps) || bps <= 0) return "";
  if (bps >= 1024 * 1024) {
    return `${(bps / (1024 * 1024)).toFixed(1)} MB/s`;
  }
  if (bps >= 1024) {
    return `${(bps / 1024).toFixed(0)} KB/s`;
  }
  return `${Math.round(bps)} B/s`;
}

function clampProgressPct(progress: number | null | undefined): number {
  const raw = typeof progress === "number" && Number.isFinite(progress) ? progress : 0;
  const clamped = Math.min(1, Math.max(0, raw));
  return Math.round(clamped * 100);
}

interface TransferSummaryData {
  completedFiles?: number;
  totalFiles?: number;
  bytesDone?: number;
  bytesTotal?: number;
  speedBps?: number;
  currentFile?: string;
}

function extractTransferSummary(context: Record<string, unknown> | undefined): TransferSummaryData | null {
  if (!context) return null;
  const completedFiles = typeof context.completed_files === "number" ? context.completed_files : undefined;
  const totalFiles = typeof context.total_files === "number" ? context.total_files : undefined;
  const bytesDone = typeof context.bytes_done === "number" ? context.bytes_done : undefined;
  const bytesTotal = typeof context.bytes_total === "number" ? context.bytes_total : undefined;
  const speedBps = typeof context.speed_bps === "number" ? context.speed_bps : undefined;
  const currentFile = typeof context.current_file === "string" && context.current_file.trim()
    ? context.current_file.trim()
    : undefined;

  if (
    totalFiles === undefined &&
    bytesTotal === undefined &&
    currentFile === undefined
  ) {
    return null;
  }

  return { completedFiles, totalFiles, bytesDone, bytesTotal, speedBps, currentFile };
}

function getStepIcon(status: StepStatus) {
  switch (status) {
    case "COMPLETED":
      return (
        <span
          data-testid="step-icon-completed"
          className="flex h-6 w-6 items-center justify-center rounded-full bg-status-success-bg text-status-success"
        >
          <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
          </svg>
        </span>
      );
    case "IN_PROGRESS":
      return (
        <span
          data-testid="step-icon-in-progress"
          className="flex h-6 w-6 items-center justify-center rounded-full bg-status-info-bg text-status-info"
        >
          <svg className="h-4 w-4 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
            <path
              className="opacity-75"
              fill="currentColor"
              d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
            />
          </svg>
        </span>
      );
    case "FAILED":
      return (
        <span
          data-testid="step-icon-failed"
          className="flex h-6 w-6 items-center justify-center rounded-full bg-status-danger-bg text-status-danger"
        >
          <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
          </svg>
        </span>
      );
    case "CANCELLED":
      return (
        <span
          data-testid="step-icon-cancelled"
          className="flex h-6 w-6 items-center justify-center rounded-full bg-status-warning-bg text-status-warning"
        >
          <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M20 12H4" />
          </svg>
        </span>
      );
    case "SKIPPED":
      return (
        <span
          data-testid="step-icon-skipped"
          className="flex h-6 w-6 items-center justify-center rounded-full bg-surface-muted text-text-muted"
        >
          <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M13 5l7 7-7 7M5 5l7 7-7 7" />
          </svg>
        </span>
      );
    default:
      return (
        <span
          data-testid="step-icon-pending"
          className="flex h-6 w-6 items-center justify-center rounded-full border-2 border-border-default"
        />
      );
  }
}

function getCheckStatusIcon(status: string, parentTerminal: boolean) {
  const effective = parentTerminal && status === "running" ? "failed" : status;
  switch (effective) {
    case "passed":
      return (
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-status-success-bg text-status-success">
          <svg className="h-2.5 w-2.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M5 13l4 4L19 7" />
          </svg>
        </span>
      );
    case "running":
      return (
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-status-info-bg text-status-info">
          <svg className="h-2.5 w-2.5 animate-spin" fill="none" viewBox="0 0 24 24">
            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
          </svg>
        </span>
      );
    case "warned":
      return (
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-status-warning-bg text-status-warning">
          <svg className="h-2.5 w-2.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2.5} d="M12 9v4m0 4h.01" />
          </svg>
        </span>
      );
    case "failed":
      return (
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-status-danger-bg text-status-danger">
          <svg className="h-2.5 w-2.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={3} d="M6 18L18 6M6 6l12 12" />
          </svg>
        </span>
      );
    case "skipped":
      return (
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-surface-card text-text-muted border border-border-subtle">
          <svg className="h-2.5 w-2.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2.5} d="M5 12h14" />
          </svg>
        </span>
      );
    default:
      return (
        <span className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full border border-border-default bg-surface-card" />
      );
  }
}

function ArtifactProgressList({
  artifacts,
}: {
  artifacts: OperationArtifactProgress[];
}) {
  return (
    <div
      data-testid="step-artifact-list"
      className="mt-2 rounded-lg border border-border-subtle bg-surface-muted p-2 space-y-1.5"
    >
      {artifacts.map((art, idx) => {
        const pct = Math.max(0, Math.min(100, Math.round(art.progress_pct ?? 0)));
        const isActive = art.status === "downloading" || art.status === "patching";
        let statusLabel = "Pending";
        let statusTone = "text-text-muted";
        if (art.status === "cached") {
          statusLabel = "✓ Cached";
          statusTone = "text-status-success";
        } else if (art.status === "missing") {
          statusLabel = "Missing";
          statusTone = "text-status-danger";
        } else if (art.status === "ready") {
          statusLabel = "✓ Ready";
          statusTone = "text-status-success";
        } else if (art.status === "patching") {
          statusLabel = "Patching…";
          statusTone = "text-status-info";
        } else if (art.status === "downloading") {
          statusLabel =
            art.bytes_done != null && art.bytes_total != null && art.bytes_total > 0
              ? `${pct}% · ${formatMb(art.bytes_done)} / ${formatMb(art.bytes_total)}`
              : `${pct}%`;
          statusTone = "text-status-info";
        }

        return (
          <div
            key={`${art.name}-${idx}`}
            data-testid={`artifact-row-${art.name}`}
            className="space-y-1"
          >
            <div className="flex items-center justify-between gap-2 text-[11px]">
              <span className="font-mono text-text-primary truncate" title={art.name}>
                {art.name}
              </span>
              <span className={`shrink-0 font-mono text-[10px] font-medium ${statusTone}`}>
                {statusLabel}
              </span>
            </div>
            {isActive && (
              <div className="h-1 w-full overflow-hidden rounded-full bg-surface-card">
                <div
                  className="h-1 rounded-full bg-accent-primary transition-all duration-300"
                  style={{ width: `${Math.max(4, pct)}%` }}
                />
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function HealthGateChecklist({
  checks,
  parentTerminal = false,
}: {
  checks: OperationHealthCheckItem[];
  parentTerminal?: boolean;
}) {
  return (
    <div
      data-testid="health-gate-checklist"
      className="mt-2 rounded-lg border border-border-subtle bg-surface-muted p-2.5 space-y-1.5"
    >
      {checks.map((chk) => {
        const effectiveStatus =
          parentTerminal && chk.status === "running" ? "failed" : chk.status;
        const detailTone =
          effectiveStatus === "failed"
            ? "text-status-danger"
            : effectiveStatus === "warned"
              ? "text-status-warning"
              : "text-text-muted";
        return (
          <div
            key={chk.id}
            data-testid={`health-gate-check-${chk.id}`}
            data-status={effectiveStatus}
            className="flex items-start justify-between gap-2 text-[11px]"
          >
            <div className="flex items-center gap-2 min-w-0">
              {getCheckStatusIcon(chk.status, parentTerminal)}
              <span className="font-medium text-text-primary truncate">
                {chk.label}
              </span>
            </div>
            {chk.detail && (
              <span
                className={`text-right font-mono text-[10px] break-words max-w-[55%] ${detailTone}`}
              >
                {chk.detail}
              </span>
            )}
          </div>
        );
      })}
    </div>
  );
}

function resolveEffectiveStepStatus(
  step: OperationStep,
  checks: OperationHealthCheckItem[],
  parentTerminal: boolean,
): StepStatus {
  if (checks.some((chk) => chk.status === "failed")) {
    return "FAILED";
  }
  if (parentTerminal && step.status === "IN_PROGRESS") {
    return "FAILED";
  }
  return step.status;
}

export const OperationStepper: React.FC<OperationStepperProps> = ({
  steps,
  currentStepId,
  nowMs,
  operationStatus,
  serverMode,
}) => {
  const parentTerminal = isOperationTerminalStatus(operationStatus);

  const hasActiveStep = Boolean(
    !parentTerminal &&
      steps?.some((s) => s.status === "IN_PROGRESS" && Boolean(s.started_at)),
  );
  const [internalNowMs, setInternalNowMs] = useState<number>(() => Date.now());

  useEffect(() => {
    if (nowMs !== undefined || !hasActiveStep) return;
    const timer = window.setInterval(() => {
      setInternalNowMs(Date.now());
    }, 250);
    return () => {
      window.clearInterval(timer);
    };
  }, [nowMs, hasActiveStep]);

  if (!steps || steps.length === 0) {
    return <div className="text-sm text-text-muted">No steps defined.</div>;
  }

  const effectiveNowMs = nowMs !== undefined ? nowMs : internalNowMs;

  return (
    <div className="space-y-1">
      <div role="status" className="sr-only">
        {!parentTerminal && steps.filter((step) => step.status === "IN_PROGRESS").map((step) => `In progress: ${resolveStepLabel(step, serverMode)}`).join(", ")}
      </div>
      {steps.map((step) => {
        const rawArtifacts = step.context?.artifacts;
        const artifacts = Array.isArray(rawArtifacts)
          ? (rawArtifacts as OperationArtifactProgress[])
          : [];
        const rawChecks = step.context?.checks;
        const checks = Array.isArray(rawChecks)
          ? (rawChecks as OperationHealthCheckItem[])
          : [];

        const effectiveStatus: StepStatus = resolveEffectiveStepStatus(
          step,
          checks,
          parentTerminal,
        );
        const isCurrent = !parentTerminal && step.step_id === currentStepId;
        let effectiveElapsedMs = step.elapsed_ms ?? 0;
        if (
          !parentTerminal &&
          effectiveStatus === "IN_PROGRESS" &&
          step.started_at &&
          effectiveNowMs !== undefined
        ) {
          const startedMs = Date.parse(step.started_at);
          if (!Number.isNaN(startedMs)) {
            effectiveElapsedMs = Math.max(effectiveElapsedMs, effectiveNowMs - startedMs);
          }
        }
        const elapsedSec = (effectiveElapsedMs / 1000).toFixed(1);
        const progressPct = clampProgressPct(step.progress);
        const transfer = extractTransferSummary(step.context);
        const isModDownload = step.step_id === "DOWNLOAD_MODS";
        const hasByteTotal = (transfer?.bytesTotal ?? 0) > 0;
        const showSlowWarning = Boolean(
          !parentTerminal &&
            effectiveStatus === "IN_PROGRESS" &&
            step.context?.slow_warning === true,
        );

        return (
          <div
            key={step.id || step.step_id}
            data-testid={`operation-step-${step.step_id}`}
            data-status={effectiveStatus}
            className={`flex items-start gap-3 rounded-lg px-2.5 py-1.5 transition-colors ${
              isCurrent
                ? "bg-status-info-bg border border-status-info-border"
                : ""
            }`}
          >
            <div className="pt-0.5">{getStepIcon(effectiveStatus)}</div>
            <div className="flex-1 min-w-0">
              <div className="flex items-center justify-between text-sm">
                <span className="font-medium text-text-primary">
                  {resolveStepLabel(step, serverMode)}
                </span>
                <span className="text-xs text-text-muted font-mono">
                  {effectiveStatus === "SKIPPED" ? (
                    <span
                      data-testid={`step-skipped-badge-${step.step_id}`}
                      className="inline-flex items-center rounded-full border border-border-subtle bg-surface-muted px-2 py-0.5 font-sans text-[10px] font-medium text-text-muted"
                    >
                      Skipped
                    </span>
                  ) : effectiveStatus === "COMPLETED" ||
                    effectiveStatus === "IN_PROGRESS" ||
                    (effectiveStatus === "FAILED" && effectiveElapsedMs > 0) ? (
                    effectiveStatus === "IN_PROGRESS" && isModDownload && hasByteTotal ? null : `${elapsedSec}s`
                  ) : (
                    effectiveStatus
                  )}
                </span>
              </div>

              {effectiveStatus === "IN_PROGRESS" && (isModDownload || step.progress !== null) && (
                <div className="mt-2">
                  <TransferProgressBar
                    label={resolveStepLabel(step, serverMode)}
                    progress={isModDownload && !hasByteTotal ? null : step.progress}
                  />
                </div>
              )}

              {transfer && (
                <div
                  data-testid={`step-transfer-summary-${step.step_id}`}
                  className="mt-2 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-md border border-border-subtle bg-surface-muted px-2.5 py-1.5 text-[11px] text-text-secondary"
                >
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono">
                    {isModDownload && effectiveStatus === "IN_PROGRESS" && hasByteTotal && (
                    <span>{progressPct}% of download size</span>
                    )}
                    {transfer.totalFiles !== undefined && (
                      <span>
                        {transfer.completedFiles ?? 0} / {transfer.totalFiles} files
                      </span>
                    )}
                    {transfer.bytesTotal !== undefined && transfer.bytesTotal > 0 && (
                      <span>
                        {formatMb(transfer.bytesDone ?? 0)} / {formatMb(transfer.bytesTotal)}
                      </span>
                    )}
                    {!hasByteTotal && (transfer.bytesDone ?? 0) > 0 && (
                      <span>{formatMb(transfer.bytesDone ?? 0)}</span>
                    )}
                    {transfer.speedBps !== undefined && transfer.speedBps > 0 && (
                      <span className="text-text-muted">{formatSpeed(transfer.speedBps)}</span>
                    )}
                  </div>
                  {transfer.currentFile && (
                    <span
                      className="font-mono text-[10px] text-text-muted truncate max-w-full"
                      title={transfer.currentFile}
                    >
                      {transfer.currentFile}
                    </span>
                  )}
                </div>
              )}

              {showSlowWarning && (
                <div
                  data-testid={`step-slow-warning-${step.step_id}`}
                  className="notice-warning mt-2"
                >
                  Taking longer than usual — still working.
                </div>
              )}

              {artifacts.length > 0 && <ArtifactProgressList artifacts={artifacts} />}
              {checks.length > 0 && (
                <HealthGateChecklist checks={checks} parentTerminal={parentTerminal} />
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
};
