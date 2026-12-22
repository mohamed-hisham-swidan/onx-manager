import { useId } from "react";
import { Icon } from "@/components/ui/Icon";

export const WINDOWS_DEFERRED_MESSAGE =
  "Not available on native Windows yet — planned for v0.1.2. Works today on Linux/macOS or via the Desktop App connected to a remote Linux panel.";

export interface WindowsDeferredHintProps {
  feature?: string;
  label?: string;
  align?: "left" | "right";
  className?: string;
  testId?: string;
}

export function WindowsDeferredHint({
  feature,
  label = "Planned for v0.1.2",
  align = "right",
  className = "",
  testId,
}: WindowsDeferredHintProps) {
  const tooltipId = useId();
  const title = feature ? `${feature} — Planned for v0.1.2` : "Planned for v0.1.2";

  return (
    <span
      data-testid={testId}
      className={`group relative inline-flex items-center ${className}`}
    >
      <span
        tabIndex={0}
        aria-describedby={tooltipId}
        className="inline-flex items-center gap-1 rounded-full border border-status-warning-border bg-status-warning-bg px-2 py-0.5 text-[11px] font-semibold text-status-warning focus:outline-none focus-visible:ring-2 focus-visible:ring-border-focus cursor-help select-none"
      >
        <Icon name="clock" size={11} />
        <span>{label}</span>
      </span>
      <span
        id={tooltipId}
        role="tooltip"
        className={`pointer-events-none absolute top-full z-30 mt-2 w-72 rounded-xl border border-border-default bg-surface-elevated p-3 text-left text-xs leading-relaxed text-text-secondary shadow-md opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-within:opacity-100 ${
          align === "left" ? "left-0" : "right-0"
        }`}
      >
        <span
          aria-hidden="true"
          className={`absolute -top-1.5 h-2.5 w-2.5 rotate-45 border-l border-t border-border-default bg-surface-elevated ${
            align === "left" ? "left-4" : "right-4"
          }`}
        />
        <span className="block font-semibold text-text-primary">{title}</span>
        <span className="mt-1 block text-text-secondary">{WINDOWS_DEFERRED_MESSAGE}</span>
      </span>
    </span>
  );
}

export interface WindowsDeferredLockedNoticeProps {
  feature: string;
  testId?: string;
  className?: string;
}

export function WindowsDeferredLockedNotice({
  feature,
  testId,
  className = "",
}: WindowsDeferredLockedNoticeProps) {
  return (
    <div
      data-testid={testId}
      role="status"
      className={`rounded-xl border border-status-warning-border bg-status-warning-bg p-4 text-sm text-text-secondary ${className}`}
    >
      <div className="flex items-start gap-3">
        <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-status-warning-border bg-surface-card text-status-warning">
          <Icon name="alert" size={16} />
        </span>
        <div className="min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <h4 className="font-semibold text-text-primary">
              {feature} is unavailable on native Windows
            </h4>
            <span className="inline-flex items-center rounded-full border border-status-warning-border bg-surface-card px-2 py-0.5 text-[11px] font-semibold text-status-warning">
              Planned for v0.1.2
            </span>
          </div>
          <p className="text-xs leading-relaxed text-text-secondary">
            {WINDOWS_DEFERRED_MESSAGE}
          </p>
        </div>
      </div>
    </div>
  );
}
