import React, { useState } from "react";
import { Icon } from "@/components/ui/Icon";

export const TIMEOUT_PRESETS_MINUTES = [
  { minutes: 10, label: "10m" },
  { minutes: 15, label: "15m (Default)" },
  { minutes: 30, label: "30m" },
  { minutes: 45, label: "45m" },
] as const;

export interface AdvancedOptionsDisclosureProps {
  title?: string;
  summaryBadge?: string | null;
  defaultOpen?: boolean;
  showTimeoutControl?: boolean;
  timeoutSeconds?: number | null;
  onTimeoutSecondsChange?: (seconds: number | null) => void;
  disabled?: boolean;
  testId?: string;
  children?: React.ReactNode;
}

/**
 * Collapsed-by-default disclosure shared across Install Modpack and Change Version.
 * Optionally renders the reusable Operation Timeout preset/custom control.
 */
export function AdvancedOptionsDisclosure({
  title = "Advanced Options",
  summaryBadge,
  defaultOpen = false,
  showTimeoutControl = true,
  timeoutSeconds = null,
  onTimeoutSecondsChange,
  disabled = false,
  testId = "advanced-options-disclosure",
  children,
}: AdvancedOptionsDisclosureProps) {
  const [isOpen, setIsOpen] = useState(defaultOpen);
  const effectiveMinutes =
    timeoutSeconds != null ? Math.round(timeoutSeconds / 60) : 15;
  const isCustomMinutes =
    timeoutSeconds != null &&
    !TIMEOUT_PRESETS_MINUTES.some((p) => p.minutes === effectiveMinutes);

  return (
    <div
      data-testid={testId}
      className="rounded-xl border border-border-subtle bg-surface-card overflow-hidden"
    >
      <button
        type="button"
        data-testid={`${testId}-toggle`}
        aria-expanded={isOpen}
        onClick={() => setIsOpen((prev) => !prev)}
        className="flex w-full items-center justify-between gap-2 px-4 py-2.5 text-left text-xs font-semibold text-text-secondary hover:bg-surface-hover transition-colors cursor-pointer"
      >
        <span className="inline-flex items-center gap-2">
          <Icon name="settings" size={13} className="text-text-muted" />
          <span>{title}</span>
          {summaryBadge && (
            <span className="rounded-full border border-border-subtle bg-surface-elevated px-2 py-0.5 text-[10px] font-medium text-text-primary">
              {summaryBadge}
            </span>
          )}
        </span>
        <Icon
          name={isOpen ? "chevron-up" : "chevron-down"}
          size={14}
          className="text-text-muted"
        />
      </button>

      {isOpen && (
        <div className="border-t border-border-subtle px-4 py-3.5 space-y-4">
          {showTimeoutControl && onTimeoutSecondsChange && (
            <div className="space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label
                  htmlFor={`${testId}-timeout-minutes`}
                  className="text-xs font-semibold text-text-primary"
                >
                  Operation Timeout
                </label>
                <span className="text-[11px] text-text-muted">
                  Soft notice at 10m · auto-stop at {effectiveMinutes}m
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {TIMEOUT_PRESETS_MINUTES.map((preset) => {
                  const selected =
                    preset.minutes === 15
                      ? timeoutSeconds == null || timeoutSeconds === 900
                      : timeoutSeconds === preset.minutes * 60;
                  return (
                    <button
                      key={preset.minutes}
                      type="button"
                      disabled={disabled}
                      data-testid={`timeout-preset-${preset.minutes}m`}
                      onClick={() =>
                        onTimeoutSecondsChange(
                          preset.minutes === 15 ? null : preset.minutes * 60,
                        )
                      }
                      className={`rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                        selected
                          ? "border-accent-primary bg-accent-primary/10 text-accent-primary"
                          : "border-border-default bg-surface-page text-text-secondary hover:bg-surface-hover"
                      }`}
                    >
                      {preset.label}
                    </button>
                  );
                })}
                <div className="inline-flex items-center gap-1.5 ml-1">
                  <input
                    id={`${testId}-timeout-minutes`}
                    data-testid="timeout-custom-minutes-input"
                    type="number"
                    min={1}
                    max={120}
                    disabled={disabled}
                    value={isCustomMinutes ? effectiveMinutes : ""}
                    placeholder="Custom"
                    aria-label="Custom timeout in minutes"
                    onChange={(event) => {
                      const raw = event.target.value.trim();
                      if (!raw) {
                        onTimeoutSecondsChange(null);
                        return;
                      }
                      const parsed = Number.parseInt(raw, 10);
                      if (Number.isFinite(parsed) && parsed >= 1 && parsed <= 120) {
                        onTimeoutSecondsChange(parsed * 60);
                      }
                    }}
                    className="w-20 rounded-lg border border-border-default bg-surface-page px-2 py-1 text-xs text-text-primary placeholder:text-text-muted focus:border-accent-primary focus:outline-none"
                  />
                  <span className="text-[11px] text-text-muted">min</span>
                </div>
              </div>
            </div>
          )}

          {children}
        </div>
      )}
    </div>
  );
}
