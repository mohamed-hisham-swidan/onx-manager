import { create } from "zustand";
import { parseServerDate } from "@/server_manager/utils/format";

const STORAGE_KEY = "onx.attention.acknowledged";

export const ATTENTION_STATUSES = new Set([
  "crashed",
  "broken",
  "provisioning_failed",
]);

export function isAttentionStatus(status: string | null | undefined): boolean {
  return Boolean(status && ATTENTION_STATUSES.has(status));
}

export interface AcknowledgedAttentionRecord {
  status: string;
  updatedAt: string;
  acknowledgedAtMs: number;
}

type AcknowledgedMap = Record<string, AcknowledgedAttentionRecord>;

function readStoredAcknowledged(): AcknowledgedMap {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return {};
    }
    const result: AcknowledgedMap = {};
    for (const [serverId, entry] of Object.entries(parsed)) {
      if (!entry || typeof entry !== "object") continue;
      const rec = entry as Record<string, unknown>;
      if (
        typeof rec.status === "string" &&
        typeof rec.updatedAt === "string" &&
        typeof rec.acknowledgedAtMs === "number" &&
        Number.isFinite(rec.acknowledgedAtMs)
      ) {
        result[serverId] = {
          status: rec.status,
          updatedAt: rec.updatedAt,
          acknowledgedAtMs: rec.acknowledgedAtMs,
        };
      }
    }
    return result;
  } catch {
    return {};
  }
}

function writeStoredAcknowledged(map: AcknowledgedMap): void {
  if (typeof window === "undefined") return;
  try {
    if (Object.keys(map).length === 0) {
      window.localStorage.removeItem(STORAGE_KEY);
    } else {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(map));
    }
  } catch {
    // Ignore storage failures (e.g. private mode / quota)
  }
}

export function isServerAttentionAcknowledged(
  server: { status: string; updated_at?: string | null },
  record: AcknowledgedAttentionRecord | undefined,
): boolean {
  if (!record || !isAttentionStatus(server.status)) return false;
  if (record.status !== server.status) return false;

  const serverUpdatedAt = server.updated_at ?? "";
  if (record.updatedAt === serverUpdatedAt) return true;

  const serverMs = parseServerDate(serverUpdatedAt)?.getTime() ?? null;
  const recordMs = parseServerDate(record.updatedAt)?.getTime() ?? null;
  if (serverMs !== null && recordMs !== null) {
    return serverMs <= recordMs;
  }
  if (serverMs !== null && record.updatedAt === "") {
    return serverMs <= record.acknowledgedAtMs;
  }
  return false;
}

interface AttentionAckState {
  acknowledgedByServerId: AcknowledgedMap;
  acknowledge: (serverId: string, status: string, updatedAt?: string | null) => void;
  clearServer: (serverId: string) => void;
  clear: () => void;
}

export const useAttentionAckStore = create<AttentionAckState>((set, get) => ({
  acknowledgedByServerId: readStoredAcknowledged(),

  acknowledge: (serverId, status, updatedAt = "") => {
    if (!serverId || !isAttentionStatus(status)) return;
    const normalizedUpdatedAt = updatedAt ?? "";
    const existing = get().acknowledgedByServerId[serverId];
    if (
      existing &&
      existing.status === status &&
      existing.updatedAt === normalizedUpdatedAt
    ) {
      return;
    }
    const next: AcknowledgedMap = {
      ...get().acknowledgedByServerId,
      [serverId]: {
        status,
        updatedAt: normalizedUpdatedAt,
        acknowledgedAtMs: Date.now(),
      },
    };
    writeStoredAcknowledged(next);
    set({ acknowledgedByServerId: next });
  },

  clearServer: (serverId) => {
    if (!serverId || !(serverId in get().acknowledgedByServerId)) return;
    const next = { ...get().acknowledgedByServerId };
    delete next[serverId];
    writeStoredAcknowledged(next);
    set({ acknowledgedByServerId: next });
  },

  clear: () => {
    writeStoredAcknowledged({});
    set({ acknowledgedByServerId: {} });
  },
}));
