import { useMemo } from "react";
import { useAuthPermissions } from "@/hooks/useAuthPermissions";
import { createAuthenticatedApi } from "@/services/api";
import { formatDateTime } from "@/server_manager/utils/format";
import type { BackupResponse, ScheduleResponse } from "@/types";

export interface TierMeta {
  label: string;
  subtitle: string;
  shortDesc: string;
}

export const TIER_META: Record<"tier_1" | "tier_2", TierMeta> = {
  tier_1: {
    label: "Quick Snapshot",
    subtitle: "Fast local copy · Keeps last 5",
    shortDesc: "Fast local copy for instant rollbacks. Keeps last 5.",
  },
  tier_2: {
    label: "Encrypted Archive",
    subtitle: "Compressed AES-256 archive · 7 daily + 4 weekly",
    shortDesc: "Compressed AES-256-GCM archive. Keeps 7 daily + 4 weekly.",
  },
};

export function getTierMeta(tier: string): TierMeta {
  return tier === "tier_2" ? TIER_META.tier_2 : TIER_META.tier_1;
}

export interface ScopeMeta {
  value: string;
  label: string;
  shortLabel: string;
}

export const BACKUP_SCOPES: ScopeMeta[] = [
  { value: "full", label: "Full Server", shortLabel: "Full" },
  { value: "worlds", label: "All Worlds", shortLabel: "Worlds" },
  { value: "world", label: "Overworld Only", shortLabel: "Overworld" },
  { value: "nether", label: "Nether Only", shortLabel: "Nether" },
  { value: "end", label: "The End Only", shortLabel: "The End" },
  { value: "plugins", label: "Plugins / Mods", shortLabel: "Plugins" },
  { value: "config", label: "Configuration Only", shortLabel: "Config" },
];

const SCOPE_MAP = new Map(BACKUP_SCOPES.map((s) => [s.value, s]));

export function getScopeMeta(scope: string): ScopeMeta {
  return (
    SCOPE_MAP.get(scope) ?? {
      value: scope,
      label: scope.charAt(0).toUpperCase() + scope.slice(1),
      shortLabel: scope.charAt(0).toUpperCase() + scope.slice(1),
    }
  );
}

export interface StatusMeta {
  label: string;
  badgeClass: string;
  pulse: boolean;
}

export const STATUS_META: Record<string, StatusMeta> = {
  completed: {
    label: "Completed",
    badgeClass: "bg-status-success-bg text-status-success border border-status-success-border",
    pulse: false,
  },
  in_progress: {
    label: "In Progress",
    badgeClass: "bg-status-info-bg text-status-info border border-status-info-border",
    pulse: true,
  },
  pending: {
    label: "Pending",
    badgeClass: "bg-status-warning-bg text-status-warning border border-status-warning-border",
    pulse: false,
  },
  failed: {
    label: "Failed",
    badgeClass: "bg-status-danger-bg text-status-danger border border-status-danger-border",
    pulse: false,
  },
  failed_timeout: {
    label: "Timed Out",
    badgeClass: "bg-status-warning-bg text-status-warning border border-status-warning-border",
    pulse: false,
  },
};

export function getStatusMeta(status: string): StatusMeta {
  if (STATUS_META[status]) {
    return STATUS_META[status];
  }
  const normalized = status === "running" ? "in_progress" : status;
  if (STATUS_META[normalized]) {
    return STATUS_META[normalized];
  }
  return {
    label: status.charAt(0).toUpperCase() + status.slice(1).replace(/_/g, " "),
    badgeClass: "bg-surface-elevated text-text-secondary border border-border-subtle",
    pulse: false,
  };
}

export function resolveBackupServer(
  backup: BackupResponse,
  serverMap: Map<string, string>,
  serversResolved: boolean,
): { name: string; deleted: boolean } {
  const fromList = serverMap.get(backup.server_id);
  if (fromList) {
    return { name: fromList, deleted: false };
  }
  if (backup.server_name) {
    return { name: backup.server_name, deleted: Boolean(backup.server_deleted) };
  }
  if (backup.server_deleted || serversResolved) {
    return { name: "Deleted Server", deleted: true };
  }
  return { name: "Loading server…", deleted: false };
}

export function formatShortDateTime(dateStr: string | null | undefined): string {
  if (!dateStr) return "—";
  const d = new Date(dateStr);
  if (Number.isNaN(d.getTime())) return formatDateTime(dateStr);
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  }).format(d);
}

export interface SchedulePreset {
  id: string;
  label: string;
  cron: string;
}

export const SCHEDULE_PRESETS: SchedulePreset[] = [
  { id: "6h", label: "Every 6 hours", cron: "0 */6 * * *" },
  { id: "daily_3am", label: "Daily at 3:00 AM", cron: "0 3 * * *" },
  { id: "daily_midnight", label: "Daily at Midnight", cron: "0 0 * * *" },
  { id: "weekly_sun", label: "Weekly (Sunday 3:00 AM)", cron: "0 3 * * sun" },
  { id: "custom", label: "Custom Cron...", cron: "" },
];

export type ScheduleFrequency = "hourly" | "daily" | "weekly" | "monthly";

export interface VisualCronSchedule {
  frequency: ScheduleFrequency;
  /** Minute of the hour (0-59). Used by every frequency. */
  minute: number;
  /** Hour of the day (0-23). Used by daily, weekly, and monthly frequencies. */
  hour: number;
  /** Hour interval for hourly schedules. */
  interval: number;
  /** Day-of-week indexes (0 = Sunday). Used by weekly schedules. */
  days: number[];
  /** Day of month (1-28). Used by monthly schedules. */
  dayOfMonth: number;
}

export const WEEKDAY_LABELS = [
  "Sun",
  "Mon",
  "Tue",
  "Wed",
  "Thu",
  "Fri",
  "Sat",
] as const;

/** Canonical unambiguous 3-letter cron weekday names (aligned with APScheduler 3.x). */
export const WEEKDAY_CRON_NAMES = [
  "sun",
  "mon",
  "tue",
  "wed",
  "thu",
  "fri",
  "sat",
] as const;

const WEEKDAY_NAME_TO_INDEX: Record<string, number> = {
  sun: 0,
  mon: 1,
  tue: 2,
  wed: 3,
  thu: 4,
  fri: 5,
  sat: 6,
};

export const HOURLY_INTERVALS = [1, 2, 3, 4, 6, 8, 12] as const;
export const SCHEDULE_MINUTE_OPTIONS = [0, 15, 30, 45] as const;
export const MONTHLY_DAY_OPTIONS = Array.from({ length: 28 }, (_, index) => index + 1);

export const DEFAULT_VISUAL_SCHEDULE: VisualCronSchedule = {
  frequency: "daily",
  minute: 0,
  hour: 4,
  interval: 1,
  days: [0],
  dayOfMonth: 1,
};

function padTwo(value: number): string {
  return String(value).padStart(2, "0");
}

function parseCronNumber(field: string, min: number, max: number): number | null {
  if (!/^\d+$/.test(field)) return null;
  const value = Number(field);
  if (!Number.isInteger(value) || value < min || value > max) return null;
  return value;
}

function parseWeekdays(field: string): number[] | null {
  if (!field || field === "*" || field === "?") return null;
  const days: number[] = [];
  for (const part of field.split(",")) {
    const lower = part.trim().toLowerCase();
    if (lower in WEEKDAY_NAME_TO_INDEX) {
      const day = WEEKDAY_NAME_TO_INDEX[lower];
      if (!days.includes(day)) days.push(day);
      continue;
    }
    const parsed = parseCronNumber(lower, 0, 7);
    if (parsed === null) return null;
    const day = parsed === 7 ? 0 : parsed;
    if (!days.includes(day)) days.push(day);
  }
  return days.length > 0 ? days.sort((a, b) => a - b) : null;
}

/**
 * Parses a standard 5-field cron expression into the visual schedule model.
 * Returns null for expressions the visual builder cannot represent faithfully.
 */
export function parseCronExpression(expr: string): VisualCronSchedule | null {
  const trimmed = expr.trim();
  if (!trimmed) return null;
  const parts = trimmed.split(/\s+/);
  if (parts.length !== 5) return null;

  const [minuteField, hourField, domField, monthField, dowField] = parts;
  if (monthField !== "*") return null;

  const minute = parseCronNumber(minuteField, 0, 59);
  if (minute === null) return null;

  if (hourField === "*" || hourField.startsWith("*/")) {
    if (domField !== "*" || dowField !== "*") return null;
    let interval = 1;
    if (hourField !== "*") {
      const parsedInterval = parseCronNumber(hourField.slice(2), 1, 23);
      if (
        parsedInterval === null ||
        !HOURLY_INTERVALS.includes(parsedInterval as (typeof HOURLY_INTERVALS)[number])
      ) {
        return null;
      }
      interval = parsedInterval;
    }
    return {
      ...DEFAULT_VISUAL_SCHEDULE,
      frequency: "hourly",
      minute,
      interval,
    };
  }

  const hour = parseCronNumber(hourField, 0, 23);
  if (hour === null) return null;

  if (domField === "*" && dowField === "*") {
    return {
      ...DEFAULT_VISUAL_SCHEDULE,
      frequency: "daily",
      minute,
      hour,
    };
  }

  if (domField === "*") {
    const days = parseWeekdays(dowField);
    if (!days) return null;
    return {
      ...DEFAULT_VISUAL_SCHEDULE,
      frequency: "weekly",
      minute,
      hour,
      days,
    };
  }

  if (dowField === "*") {
    const dayOfMonth = parseCronNumber(domField, 1, 28);
    if (dayOfMonth === null) return null;
    return {
      ...DEFAULT_VISUAL_SCHEDULE,
      frequency: "monthly",
      minute,
      hour,
      dayOfMonth,
    };
  }

  return null;
}

export function buildCronExpression(schedule: VisualCronSchedule): string {
  const minute = Math.min(59, Math.max(0, Math.round(schedule.minute)));
  const hour = Math.min(23, Math.max(0, Math.round(schedule.hour)));

  switch (schedule.frequency) {
    case "hourly": {
      const interval = Math.max(1, Math.round(schedule.interval));
      if (interval === 1) return `${minute} * * * *`;
      return `${minute} */${interval} * * *`;
    }
    case "weekly": {
      const days = Array.from(new Set(schedule.days.length > 0 ? schedule.days : [0]))
        .filter((day) => day >= 0 && day <= 6)
        .sort((a, b) => a - b);
      const dayField = (days.length > 0 ? days : [0])
        .map((day) => WEEKDAY_CRON_NAMES[day] ?? "sun")
        .join(",");
      return `${minute} ${hour} * * ${dayField}`;
    }
    case "monthly": {
      const dayOfMonth = Math.min(28, Math.max(1, Math.round(schedule.dayOfMonth)));
      return `${minute} ${hour} ${dayOfMonth} * *`;
    }
    case "daily":
    default:
      return `${minute} ${hour} * * *`;
  }
}

function isValidCronField(field: string, min: number, max: number): boolean {
  if (!field) return false;

  return field.split(",").every((part) => {
    const segments = part.split("/");
    if (segments.length > 2) return false;

    const [rangePart, stepPart] = segments;
    if (stepPart !== undefined) {
      const step = parseCronNumber(stepPart, 1, max);
      if (step === null) return false;
    }

    if (rangePart === "*") return true;

    if (rangePart.includes("-")) {
      const rangeSegments = rangePart.split("-");
      if (rangeSegments.length !== 2) return false;
      const start = parseCronNumber(rangeSegments[0], min, max);
      const end = parseCronNumber(rangeSegments[1], min, max);
      return start !== null && end !== null && start <= end;
    }

    return parseCronNumber(rangePart, min, max) !== null;
  });
}

function parseDowAtom(atom: string): number | null {
  const lower = atom.trim().toLowerCase();
  if (lower in WEEKDAY_NAME_TO_INDEX) {
    return WEEKDAY_NAME_TO_INDEX[lower];
  }
  return parseCronNumber(lower, 0, 7);
}

function isValidDowField(field: string): boolean {
  if (!field) return false;
  return field.split(",").every((part) => {
    const segments = part.split("/");
    if (segments.length > 2) return false;
    const [rangePart, stepPart] = segments;
    if (stepPart !== undefined) {
      const step = parseCronNumber(stepPart, 1, 7);
      if (step === null) return false;
    }
    if (rangePart === "*") return true;
    if (rangePart.includes("-")) {
      const rangeSegments = rangePart.split("-");
      if (rangeSegments.length !== 2) return false;
      const start = parseDowAtom(rangeSegments[0]);
      const end = parseDowAtom(rangeSegments[1]);
      return start !== null && end !== null;
    }
    return parseDowAtom(rangePart) !== null;
  });
}

/**
 * Validates basic 5-field cron syntax (including canonical 3-letter weekday names).
 */
export function isValidCronExpression(expr: string): boolean {
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return false;
  const [minute, hour, dom, month, dow] = parts;
  return (
    isValidCronField(minute, 0, 59) &&
    isValidCronField(hour, 0, 23) &&
    isValidCronField(dom, 1, 31) &&
    isValidCronField(month, 1, 12) &&
    isValidDowField(dow)
  );
}

export function describeCronSchedule(schedule: VisualCronSchedule): string {
  const time = `${padTwo(schedule.hour)}:${padTwo(schedule.minute)}`;

  switch (schedule.frequency) {
    case "hourly":
      return schedule.interval === 1
        ? `Every hour at :${padTwo(schedule.minute)}`
        : `Every ${schedule.interval} hours at :${padTwo(schedule.minute)}`;
    case "weekly": {
      const days = Array.from(new Set(schedule.days.length > 0 ? schedule.days : [0]))
        .sort((a, b) => a - b)
        .map((day) => WEEKDAY_LABELS[day] ?? "Sun");
      return `Every ${days.join(", ")} at ${time}`;
    }
    case "monthly":
      return `On day ${schedule.dayOfMonth} of every month at ${time}`;
    case "daily":
    default:
      return `Every day at ${time}`;
  }
}

export function describeCronExpression(expr: string): string {
  const trimmed = expr.trim();
  const parsed = parseCronExpression(trimmed);
  if (parsed) return describeCronSchedule(parsed);
  return `Cron (${trimmed})`;
}

/**
 * Returns a sentence-style preview for the schedule picker, or null when the
 * expression is not a valid/representable 5-field cron expression.
 */
export function formatCronPreview(expr: string): string | null {
  const parsed = parseCronExpression(expr);
  if (!parsed) return null;
  const description = describeCronSchedule(parsed);
  return `Runs ${description.charAt(0).toLowerCase()}${description.slice(1)}`;
}

export function isBackupSchedule(schedule: ScheduleResponse): boolean {
  return schedule.task_name === "run_backup_task" || schedule.task_name === "backup";
}

export function useBackupPermissions(serverId?: string) {
  const api = useMemo(() => {
    try {
      return createAuthenticatedApi();
    } catch {
      return null;
    }
  }, []);

  const canQueryMe = Boolean(api && typeof api.getMe === "function");
  const auth = useAuthPermissions();
  const fallback = !canQueryMe && !auth.user;

  return {
    canCreate: fallback || auth.canBackups(serverId),
    canRestore: fallback || auth.canBackups(serverId),
    canDelete: fallback || auth.canBackups(serverId),
    canManageSchedules: fallback || auth.canBackups(serverId),
    canManageForServer: (targetServerId?: string) => fallback || auth.canBackups(targetServerId),
  };
}
