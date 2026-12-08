import { useId, useMemo, useState } from "react";
import {
  DEFAULT_VISUAL_SCHEDULE,
  HOURLY_INTERVALS,
  MONTHLY_DAY_OPTIONS,
  SCHEDULE_MINUTE_OPTIONS,
  WEEKDAY_LABELS,
  buildCronExpression,
  formatCronPreview,
  isValidCronExpression,
  parseCronExpression,
} from "./backupUtils";
import type {
  ScheduleFrequency,
  VisualCronSchedule,
} from "./backupUtils";

export interface SchedulePickerProps {
  value: string;
  onChange: (cronExpression: string) => void;
  disabled?: boolean;
}

type PickerMode = "visual" | "custom";

const FREQUENCY_OPTIONS: Array<{ value: ScheduleFrequency; label: string }> = [
  { value: "hourly", label: "Hourly" },
  { value: "daily", label: "Daily" },
  { value: "weekly", label: "Weekly" },
  { value: "monthly", label: "Monthly" },
];

function padTwo(value: number): string {
  return String(value).padStart(2, "0");
}

export function SchedulePicker({
  value,
  onChange,
  disabled = false,
}: SchedulePickerProps) {
  const baseId = useId();
  const parsed = useMemo(() => parseCronExpression(value), [value]);
  const [mode, setMode] = useState<PickerMode>(() => (parsed ? "visual" : "custom"));
  const effectiveMode: PickerMode = mode === "visual" && !parsed ? "custom" : mode;

  const visual = parsed ?? DEFAULT_VISUAL_SCHEDULE;
  const preview = formatCronPreview(value);
  const validSyntax = isValidCronExpression(value);
  const customInvalid =
    effectiveMode === "custom" && value.trim().length > 0 && !validSyntax;

  const updateVisual = (patch: Partial<VisualCronSchedule>) => {
    onChange(buildCronExpression({ ...visual, ...patch }));
  };

  const handleFrequencyChange = (frequency: ScheduleFrequency) => {
    updateVisual({ frequency });
  };

  const handleTimeChange = (raw: string) => {
    const [hour, minute] = raw.split(":").map(Number);
    if (!Number.isInteger(hour) || !Number.isInteger(minute)) return;
    updateVisual({ hour, minute });
  };

  const toggleWeekday = (day: number) => {
    const selected = visual.days.includes(day);
    if (selected && visual.days.length === 1) return;
    const nextDays = selected
      ? visual.days.filter((candidate) => candidate !== day)
      : [...visual.days, day].sort((a, b) => a - b);
    updateVisual({ days: nextDays });
  };

  const switchToCustom = () => setMode("custom");

  const switchToVisual = () => {
    setMode("visual");
    if (!parsed) {
      onChange(buildCronExpression(DEFAULT_VISUAL_SCHEDULE));
    }
  };

  const timeValue = `${padTwo(visual.hour)}:${padTwo(visual.minute)}`;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium text-text-secondary">Frequency</span>
        <button
          type="button"
          onClick={effectiveMode === "visual" ? switchToCustom : switchToVisual}
          disabled={disabled}
          className="text-xs font-medium text-text-muted underline underline-offset-2 hover:text-text-primary disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
        >
          {effectiveMode === "visual" ? "Custom cron" : "Visual picker"}
        </button>
      </div>

      {effectiveMode === "visual" ? (
        <div className="space-y-3">
          <div
            role="group"
            aria-label="Schedule frequency"
            className="grid grid-cols-2 sm:grid-cols-4 gap-2"
          >
            {FREQUENCY_OPTIONS.map((option) => {
              const selected = visual.frequency === option.value;
              return (
                <button
                  key={option.value}
                  type="button"
                  aria-pressed={selected}
                  onClick={() => handleFrequencyChange(option.value)}
                  disabled={disabled}
                  className={`rounded-lg border px-3 py-2 text-center text-xs font-medium transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
                    selected
                      ? "border-accent-primary bg-accent-primary/10 text-text-primary"
                      : "border-border-subtle bg-surface-page text-text-secondary hover:bg-surface-hover"
                  }`}
                >
                  {option.label}
                </button>
              );
            })}
          </div>

          {visual.frequency === "hourly" && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label
                  htmlFor={`${baseId}-hourly-interval`}
                  className="block text-xs font-medium text-text-secondary mb-1.5"
                >
                  Interval
                </label>
                <select
                  id={`${baseId}-hourly-interval`}
                  aria-label="Hourly interval"
                  value={visual.interval}
                  onChange={(event) =>
                    updateVisual({ interval: Number(event.target.value) })
                  }
                  disabled={disabled}
                  className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus"
                >
                  {HOURLY_INTERVALS.map((interval) => (
                    <option key={interval} value={interval}>
                      {interval === 1 ? "Every hour" : `Every ${interval} hours`}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label
                  htmlFor={`${baseId}-hourly-minute`}
                  className="block text-xs font-medium text-text-secondary mb-1.5"
                >
                  Minute
                </label>
                <select
                  id={`${baseId}-hourly-minute`}
                  aria-label="Hourly minute"
                  value={visual.minute}
                  onChange={(event) =>
                    updateVisual({ minute: Number(event.target.value) })
                  }
                  disabled={disabled}
                  className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus"
                >
                  {SCHEDULE_MINUTE_OPTIONS.map((minute) => (
                    <option key={minute} value={minute}>
                      :{padTwo(minute)}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          )}

          {visual.frequency === "weekly" && (
            <div className="space-y-2">
              <span className="block text-xs font-medium text-text-secondary">
                Days of week
              </span>
              <div
                role="group"
                aria-label="Days of week"
                className="flex flex-wrap gap-1.5"
              >
                {WEEKDAY_LABELS.map((label, day) => {
                  const selected = visual.days.includes(day);
                  const isOnlySelectedDay = selected && visual.days.length === 1;
                  return (
                    <button
                      key={label}
                      type="button"
                      aria-pressed={selected}
                      onClick={() => toggleWeekday(day)}
                      disabled={disabled || isOnlySelectedDay}
                      title={
                        isOnlySelectedDay
                          ? "At least one day must remain selected"
                          : undefined
                      }
                      className={`rounded-full border px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer disabled:cursor-not-allowed ${
                        selected
                          ? "border-accent-primary bg-accent-primary/10 text-text-primary"
                          : "border-border-subtle bg-surface-page text-text-secondary hover:bg-surface-hover"
                      }`}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {visual.frequency === "monthly" && (
            <div>
              <label
                htmlFor={`${baseId}-monthly-day`}
                className="block text-xs font-medium text-text-secondary mb-1.5"
              >
                Day of month
              </label>
              <select
                id={`${baseId}-monthly-day`}
                aria-label="Day of month"
                value={visual.dayOfMonth}
                onChange={(event) =>
                  updateVisual({ dayOfMonth: Number(event.target.value) })
                }
                disabled={disabled}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus"
              >
                {MONTHLY_DAY_OPTIONS.map((day) => (
                  <option key={day} value={day}>
                    Day {day}
                  </option>
                ))}
              </select>
            </div>
          )}

          {visual.frequency !== "hourly" && (
            <div>
              <label
                htmlFor={`${baseId}-time`}
                className="block text-xs font-medium text-text-secondary mb-1.5"
              >
                Time
              </label>
              <input
                id={`${baseId}-time`}
                type="time"
                aria-label="Time of day"
                value={timeValue}
                onChange={(event) => handleTimeChange(event.target.value)}
                disabled={disabled}
                className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus"
              />
            </div>
          )}
        </div>
      ) : (
        <div className="space-y-1.5">
          <label
            htmlFor={`${baseId}-custom-cron`}
            className="block text-xs font-medium text-text-secondary"
          >
            Custom cron expression
          </label>
          <input
            id={`${baseId}-custom-cron`}
            type="text"
            aria-label="Custom cron expression"
            value={value}
            onChange={(event) => onChange(event.target.value)}
            placeholder="0 4 * * *"
            disabled={disabled}
            aria-invalid={customInvalid}
            className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 font-mono text-xs text-text-primary focus:border-border-focus focus:outline-hidden focus:ring-2 focus:ring-border-focus"
          />
          <p className="text-[11px] text-text-muted">
            Format: minute hour day month weekday
          </p>
          {customInvalid && (
            <p role="alert" className="text-xs text-status-danger">
              Enter a valid 5-field cron expression.
            </p>
          )}
        </div>
      )}

      <div
        aria-live="polite"
        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border-subtle bg-surface-muted/40 px-3 py-2"
      >
        <span
          data-testid="schedule-summary"
          className={
            preview
              ? "text-sm font-medium text-text-primary"
              : "text-xs text-text-muted"
          }
        >
          {preview ??
            (!value.trim()
              ? "Enter a cron expression to see a preview."
              : validSyntax
                ? "Valid custom cron schedule."
                : "Enter a valid 5-field cron expression.")}
        </span>
        <div className="flex items-center gap-2">
          <span
            data-testid="schedule-timezone"
            className="rounded bg-surface-card border border-border-subtle px-1.5 py-0.5 text-[10px] font-medium text-text-muted"
            title="Panel / browser timezone"
          >
            {Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"}
          </span>
          <code
            data-testid="schedule-cron"
            className="font-mono text-[11px] text-text-muted"
          >
            {value.trim() || "—"}
          </code>
        </div>
      </div>
    </div>
  );
}
