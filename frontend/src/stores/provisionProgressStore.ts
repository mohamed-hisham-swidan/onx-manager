import { create } from "zustand";
import type { ProvisioningSnapshot } from "@/server_manager/types";

export interface ProvisionProgressEvent {
  serverId: string;
  stage: string;
  percent: number | null;
  message: string;
  timestamp: number;
  snapshot?: ProvisioningSnapshot | null;
}

interface ProvisionProgressState {
  progress: Map<string, ProvisionProgressEvent>;
  setProgress: (serverId: string, event: Omit<ProvisionProgressEvent, "serverId">) => void;
  setSnapshot: (serverId: string, snapshot: ProvisioningSnapshot) => void;
  clearProgress: (serverId: string) => void;
  clear: () => void;
  getProgress: (serverId: string) => ProvisionProgressEvent | undefined;
}

const TERMINAL_STAGES = new Set(["failed", "timeout", "success", "completed"]);

function generateTimestamp(): number {
  return Date.now();
}

function deriveStageForSnapshot(
  snapshot: ProvisioningSnapshot,
  rawStage?: string,
): string {
  if (snapshot.status === "completed") return "success";
  if (snapshot.status === "failed") return "failed";
  const normalized = (rawStage || "").trim().toLowerCase();
  if (normalized && !TERMINAL_STAGES.has(normalized) && normalized !== "unknown") {
    return rawStage as string;
  }
  return snapshot.current_step_id || "download_core";
}

function shouldAcceptSnapshot(
  prev: ProvisioningSnapshot | null | undefined,
  incoming: ProvisioningSnapshot,
): boolean {
  if (!prev) return true;

  const prevAttempt = typeof prev.attempt === "number" ? prev.attempt : 1;
  const inAttempt = typeof incoming.attempt === "number" ? incoming.attempt : 1;
  if (inAttempt > prevAttempt) return true;
  if (inAttempt < prevAttempt) return false;

  if (typeof prev.revision === "number" && typeof incoming.revision === "number") {
    if (incoming.revision < prev.revision) return false;
    if (incoming.revision > prev.revision) return true;
    // Equal revision on same attempt: accept if still running or transitioning to terminal
    return prev.status === "running" || incoming.status !== "running";
  }

  // Fallback when revision is absent: never regress a terminal snapshot from the same run
  const prevTerminal = prev.status === "completed" || prev.status === "failed";
  if (
    prevTerminal &&
    incoming.status === "running" &&
    prev.run_id &&
    incoming.run_id &&
    prev.run_id === incoming.run_id
  ) {
    return false;
  }

  return true;
}

export const useProvisionProgressStore = create<ProvisionProgressState>((set, get) => ({
  progress: new Map(),

  setProgress: (serverId, event) =>
    set((state) => {
      const prev = state.progress.get(serverId);
      const prevSnap = prev?.snapshot ?? null;

      if (event.snapshot) {
        if (!shouldAcceptSnapshot(prevSnap, event.snapshot)) {
          return state;
        }
        const stage = deriveStageForSnapshot(event.snapshot, event.stage);
        const newProgress = new Map(state.progress);
        newProgress.set(serverId, {
          ...event,
          serverId,
          stage,
          percent:
            event.snapshot.status === "completed"
              ? 100
              : event.percent ?? event.snapshot.percent ?? null,
          message: event.message || event.snapshot.message || "",
          timestamp: generateTimestamp(),
          snapshot: event.snapshot,
        });
        return { progress: newProgress };
      }

      // Snapshot-less event: never let raw WS stage override an authoritative snapshot
      if (prevSnap) {
        const prevTerminal = prevSnap.status === "completed" || prevSnap.status === "failed";
        if (prevTerminal) {
          return state;
        }
        const normalizedStage = (event.stage || "").trim().toLowerCase();
        const safeStage = TERMINAL_STAGES.has(normalizedStage)
          ? prevSnap.current_step_id || prev?.stage || "verify_and_install"
          : event.stage;
        const newProgress = new Map(state.progress);
        newProgress.set(serverId, {
          ...event,
          serverId,
          stage: safeStage,
          timestamp: generateTimestamp(),
          snapshot: prevSnap,
        });
        return { progress: newProgress };
      }

      const newProgress = new Map(state.progress);
      newProgress.set(serverId, {
        ...event,
        serverId,
        timestamp: generateTimestamp(),
        snapshot: null,
      });
      return { progress: newProgress };
    }),

  setSnapshot: (serverId, snapshot) =>
    set((state) => {
      const prev = state.progress.get(serverId);
      if (!shouldAcceptSnapshot(prev?.snapshot, snapshot)) {
        return state;
      }
      const newProgress = new Map(state.progress);
      const stage = deriveStageForSnapshot(snapshot);
      newProgress.set(serverId, {
        serverId,
        stage,
        percent: snapshot.status === "completed" ? 100 : snapshot.percent ?? null,
        message: snapshot.message || "",
        timestamp: generateTimestamp(),
        snapshot,
      });
      return { progress: newProgress };
    }),

  clearProgress: (serverId) =>
    set((state) => {
      const newProgress = new Map(state.progress);
      newProgress.delete(serverId);
      return { progress: newProgress };
    }),

  clear: () => set({ progress: new Map() }),

  getProgress: (serverId) => get().progress.get(serverId),
}));

export function toProvisionProgressEvent(
  raw: Record<string, unknown>,
): Omit<ProvisionProgressEvent, "serverId"> | null {
  if (raw.event_type !== "ForgeProvisionProgressEvent") return null;

  const rawSnap = raw.snapshot;
  const snapshot =
    rawSnap && typeof rawSnap === "object" && !Array.isArray(rawSnap)
      ? (rawSnap as ProvisioningSnapshot)
      : null;

  const rawStage = typeof raw.stage === "string" ? raw.stage : undefined;
  const stage = snapshot
    ? deriveStageForSnapshot(snapshot, rawStage)
    : rawStage ?? "unknown";

  return {
    stage,
    percent:
      typeof raw.percent === "number"
        ? raw.percent
        : typeof snapshot?.percent === "number"
          ? snapshot.percent
          : null,
    message: (raw.message as string) ?? snapshot?.message ?? "",
    timestamp: generateTimestamp(),
    snapshot,
  };
}
