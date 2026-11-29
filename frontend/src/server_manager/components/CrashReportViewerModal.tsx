import { useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";
import { useClipboard } from "@/hooks/useClipboard";
import { formatDateTime } from "@/server_manager/utils/format";
import type { CrashReportSummary } from "@/server_manager/types";

export interface CrashReportViewerModalProps {
  isOpen: boolean;
  onClose: () => void;
  reports: CrashReportSummary[];
  isLoading?: boolean;
  serverName?: string;
}

export function CrashReportViewerModal({
  isOpen,
  onClose,
  reports,
  isLoading = false,
  serverName,
}: CrashReportViewerModalProps) {
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [showFullReport, setShowFullReport] = useState(false);
  const [prevIsOpen, setPrevIsOpen] = useState(isOpen);
  const { copy } = useClipboard();

  // Reset index during rendering when modal opens (React 19 pattern)
  if (isOpen !== prevIsOpen) {
    setPrevIsOpen(isOpen);
    if (isOpen) {
      setSelectedIndex(0);
      setShowFullReport(false);
    }
  }

  const currentReport: CrashReportSummary | undefined =
    reports.length > 0 ? reports[Math.min(selectedIndex, reports.length - 1)] : undefined;

  return (
    <Modal
      open={isOpen}
      onClose={onClose}
      title="Crash Report Inspector"
      ariaLabel="Crash Report Inspector"
      description={
        serverName ? `Server: ${serverName}` : "Diagnostic Details & Mod Blame"
      }
      size="2xl"
      closeOnBackdrop={true}
      closeOnEscape={true}
      closeButtonAriaLabel="Close crash report viewer"
      footer={
        <div className="flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 rounded-lg bg-surface-muted hover:bg-surface-hover text-text-primary border border-border-default text-xs font-medium transition-colors cursor-pointer"
          >
            Close
          </button>
        </div>
      }
    >
      <div className="flex flex-col gap-4 overflow-x-hidden text-text-primary">
        {isLoading ? (
          <div className="py-12 text-center text-text-muted space-y-2">
            <div className="inline-block w-6 h-6 border-2 border-status-danger border-t-transparent rounded-full animate-spin" />
            <p className="text-xs">Loading crash reports...</p>
          </div>
        ) : reports.length === 0 ? (
          <div className="py-12 text-center space-y-2">
            <Icon name="check" size={32} className="mx-auto text-status-success" />
            <p className="text-sm font-medium text-text-primary">No crash reports found</p>
            <p className="text-xs text-text-muted">
              The server directory does not contain any recorded crash reports in crash-reports/.
            </p>
          </div>
        ) : currentReport ? (
          <>
            {/* Vertical report selector when multiple reports exist */}
            {reports.length > 1 && (
              <section aria-label="Crash reports list" className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-[11px] font-semibold text-text-muted uppercase tracking-wider">
                    Crash Reports ({reports.length})
                  </span>
                </div>
                <div className="flex flex-col gap-1.5 max-h-40 overflow-y-auto overflow-x-hidden pr-0.5">
                  {reports.map((r, idx) => {
                    const isSelected = idx === selectedIndex;
                    return (
                      <button
                        key={r.filename}
                        type="button"
                        aria-label={r.filename}
                        aria-pressed={isSelected}
                        onClick={() => {
                          setSelectedIndex(idx);
                          setShowFullReport(false);
                        }}
                        className={`w-full text-left px-3 py-2 rounded-lg border transition-colors cursor-pointer flex flex-col gap-1 ${
                          isSelected
                            ? "bg-status-danger-bg/80 border-status-danger-border text-text-primary"
                            : "bg-surface-muted/50 border-border-subtle text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                        }`}
                      >
                        <div className="flex items-center justify-between gap-2 min-w-0">
                          <span
                            className={`text-xs font-mono break-all ${
                              isSelected ? "font-semibold text-status-danger" : "text-text-primary"
                            }`}
                          >
                            {r.filename}
                          </span>
                          <span className="shrink-0 text-[10px] font-mono uppercase px-1.5 py-0.5 rounded bg-surface-card border border-border-subtle text-text-muted">
                            {r.failure_code}
                          </span>
                        </div>
                        <span className="text-[11px] text-text-muted">
                          {formatDateTime(r.timestamp)}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </section>
            )}

            {/* Vertical Summary Card */}
            <section className="rounded-xl border border-border-default bg-surface-muted/30 p-4 flex flex-col gap-3">
              <div className="flex flex-col gap-1">
                <span className="text-[11px] font-semibold text-text-muted uppercase tracking-wider">
                  Failure Classification
                </span>
                <div>
                  <span
                    data-testid="failure-code-badge"
                    className="inline-flex items-center px-2.5 py-0.5 rounded-md text-[11px] font-bold font-mono uppercase bg-status-danger-bg text-status-danger border border-status-danger-border"
                  >
                    {currentReport.failure_code}
                  </span>
                </div>
              </div>

              <div className="border-t border-border-subtle pt-3 flex flex-col gap-2">
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11px] font-semibold text-text-muted uppercase tracking-wider">
                    Report File
                  </span>
                  <span className="text-xs font-mono text-text-primary break-all">
                    {currentReport.filename}
                  </span>
                </div>
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11px] font-semibold text-text-muted uppercase tracking-wider">
                    Timestamp
                  </span>
                  <span className="text-xs text-text-secondary">
                    {formatDateTime(currentReport.timestamp)}
                  </span>
                </div>
              </div>
            </section>

            {/* Blamed Mod Callout */}
            {currentReport.blamed_mod && (
              <div
                role="alert"
                data-testid="blamed-mod-callout"
                className="p-3.5 bg-status-danger-bg border border-status-danger-border rounded-xl flex items-start gap-3 text-status-danger"
              >
                <div className="p-1.5 rounded-md bg-status-danger-bg text-status-danger border border-status-danger-border shrink-0 mt-0.5">
                  <Icon name="alert" size={16} />
                </div>
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="text-xs font-semibold uppercase tracking-wider text-status-danger">
                    Blamed Mod Detected
                  </div>
                  <div className="text-sm font-bold text-text-primary flex flex-wrap items-center gap-2">
                    <span>Mod ID:</span>
                    <span className="font-mono bg-surface-card px-2 py-0.5 rounded border border-status-danger-border text-status-danger break-all">
                      {currentReport.blamed_mod}
                    </span>
                  </div>
                  <p className="text-xs text-text-secondary leading-relaxed">
                    The mod loader reported an incompatible or crashing mod exception originating
                    from this mod. Consider updating, replacing, or disabling it in the Mods tab.
                  </p>
                </div>
              </div>
            )}

            {/* Suggested Remediation */}
            {currentReport.suggested_remediation && (
              <div className="p-3.5 bg-status-info-bg border border-status-info-border rounded-xl flex items-start gap-3 text-status-info">
                <div className="p-1.5 rounded-md bg-status-info-bg text-status-info border border-status-info-border shrink-0 mt-0.5">
                  <Icon name="info" size={16} />
                </div>
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="text-xs font-semibold uppercase tracking-wider text-status-info">
                    Suggested Remediation
                  </div>
                  <p className="text-xs text-text-primary leading-relaxed break-words">
                    {currentReport.suggested_remediation}
                  </p>
                </div>
              </div>
            )}

            {/* Stack Trace Snippet (vertical-only scrolling, wrapped lines) */}
            <section className="rounded-xl border border-border-default overflow-hidden">
              <div className="flex items-center justify-between gap-2 px-3.5 py-2 bg-surface-muted/60 border-b border-border-subtle">
                <span className="text-[11px] font-semibold text-text-secondary uppercase tracking-wider">
                  Stack Trace Snippet
                </span>
                <button
                  type="button"
                  onClick={() =>
                    copy(currentReport.stack_trace_snippet, "Stack trace snippet copied!")
                  }
                  className="inline-flex items-center gap-1 text-xs text-text-secondary hover:text-text-primary bg-surface-card hover:bg-surface-hover border border-border-subtle px-2.5 py-1 rounded-md transition-colors cursor-pointer shrink-0"
                >
                  <Icon name="copy" size={12} />
                  <span>Copy Snippet</span>
                </button>
              </div>
              <div
                tabIndex={0}
                data-testid="stack-trace-snippet"
                className="bg-terminal-bg text-terminal-text font-mono text-xs p-3.5 max-h-64 overflow-y-auto overflow-x-hidden whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-relaxed select-text focus:outline-none focus:ring-1 focus:ring-inset focus:ring-border-focus"
              >
                {currentReport.stack_trace_snippet || "No stack trace extracted."}
              </div>
            </section>

            {/* Collapsible Full Crash Report (vertical-only scrolling, wrapped lines) */}
            <section className="rounded-xl border border-border-default overflow-hidden">
              <div className="flex items-center justify-between gap-2 px-3.5 py-2.5 bg-surface-muted/40">
                <button
                  type="button"
                  onClick={() => setShowFullReport((prev) => !prev)}
                  className="flex items-center gap-1.5 text-xs text-text-secondary hover:text-text-primary font-medium transition-colors cursor-pointer"
                >
                  <Icon
                    name={showFullReport ? "chevron-up" : "chevron-down"}
                    size={14}
                    className="text-text-muted"
                  />
                  <span>{showFullReport ? "Hide Full Crash Report" : "View Full Crash Report"}</span>
                </button>
                {showFullReport && (
                  <button
                    type="button"
                    onClick={() =>
                      copy(currentReport.raw_content, "Full crash report copied!")
                    }
                    className="inline-flex items-center gap-1 text-xs text-text-secondary hover:text-text-primary bg-surface-card hover:bg-surface-hover border border-border-subtle px-2.5 py-1 rounded-md transition-colors cursor-pointer shrink-0"
                  >
                    <Icon name="copy" size={12} />
                    <span>Copy Full Report</span>
                  </button>
                )}
              </div>
              {showFullReport && (
                <div
                  tabIndex={0}
                  data-testid="full-crash-content"
                  className="border-t border-border-subtle bg-terminal-bg text-terminal-text font-mono text-[11px] p-3.5 max-h-96 overflow-y-auto overflow-x-hidden whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-relaxed select-text focus:outline-none focus:ring-1 focus:ring-inset focus:ring-border-focus"
                >
                  {currentReport.raw_content}
                </div>
              )}
            </section>
          </>
        ) : null}
      </div>
    </Modal>
  );
}
