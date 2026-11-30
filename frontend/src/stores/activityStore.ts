import { create } from "zustand";
import { parseServerDate } from "@/server_manager/utils/format";

export interface ActivityEvent {
  id: string;
  event_type: string;
  server_id?: string;
  name?: string;
  message?: string;
  timestamp: number;
}

const CLEARED_BEFORE_STORAGE_KEY = "onx.activity.clearedBeforeMs";

function readStoredClearedBeforeMs(): number | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(CLEARED_BEFORE_STORAGE_KEY);
    if (!raw) return null;
    const parsed = Number(raw);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  } catch {
    return null;
  }
}

function writeStoredClearedBeforeMs(value: number | null): void {
  if (typeof window === "undefined") return;
  try {
    if (value === null) {
      window.localStorage.removeItem(CLEARED_BEFORE_STORAGE_KEY);
    } else {
      window.localStorage.setItem(CLEARED_BEFORE_STORAGE_KEY, String(value));
    }
  } catch {
    // Ignore storage failures (e.g. private mode / quota)
  }
}

interface ActivityState {
  events: ActivityEvent[];
  clearedBeforeMs: number | null;
  addEvent: (event: Omit<ActivityEvent, "id">) => void;
  setEvents: (events: Omit<ActivityEvent, "id">[]) => void;
  dismissBefore: (timestampMs: number) => void;
  resetClearedHistory: () => void;
  clear: () => void;
}

const MAX_EVENTS = 20;

let nextId = 1;

function normalize(event: Omit<ActivityEvent, "id">): ActivityEvent {
  return {
    ...event,
    id: `activity-${nextId++}`,
  };
}

export const useActivityStore = create<ActivityState>((set) => ({
  events: [],
  clearedBeforeMs: readStoredClearedBeforeMs(),
  addEvent: (event) =>
    set((state) => ({
      events: [normalize(event), ...state.events].slice(0, MAX_EVENTS),
    })),
  setEvents: (events) =>
    set({ events: events.map(normalize).slice(0, MAX_EVENTS) }),
  dismissBefore: (timestampMs) => {
    writeStoredClearedBeforeMs(timestampMs);
    set({ events: [], clearedBeforeMs: timestampMs });
  },
  resetClearedHistory: () => {
    writeStoredClearedBeforeMs(null);
    set({ clearedBeforeMs: null });
  },
  clear: () => {
    writeStoredClearedBeforeMs(null);
    set({ events: [], clearedBeforeMs: null });
  },
}));

export function toActivityEvent(raw: Record<string, unknown>): Omit<ActivityEvent, "id"> {
  const eventType = (raw.event_type as string) ?? "UnknownEvent";
  const parsed = parseServerDate(raw.timestamp as string | number | null | undefined);
  const ts = parsed ? parsed.getTime() / 1000 : Date.now() / 1000;

  return {
    event_type: eventType,
    server_id: (raw.server_id as string) ?? undefined,
    name: (raw.name as string) ?? undefined,
    message: (raw.message as string) ?? undefined,
    timestamp: ts,
  };
}
