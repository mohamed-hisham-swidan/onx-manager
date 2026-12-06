import { useEffect } from "react";
import { createAuthenticatedApi } from "@/services/api";
import { useOperationStore } from "../stores/operationStore";
import { isOperationTerminalStatus } from "./useServerActiveOperation";
import type { OperationDetail } from "../types";

interface PollerEntry {
  refCount: number;
  timer: number | null;
  inFlight: boolean;
  fetchFn: (id: string) => Promise<OperationDetail>;
}

const activePollers = new Map<string, PollerEntry>();

function stopEntry(operationId: string, entry: PollerEntry) {
  if (entry.timer !== null) {
    window.clearInterval(entry.timer);
    entry.timer = null;
  }
  activePollers.delete(operationId);
}

/**
 * Reference-counted single poller per operation ID.
 * Ensures at most ONE 1.5s poll loop runs for a given operation even when
 * OperationDrawer, UpgradePinnedBanner, and a wizard are mounted together.
 */
export function useOperationPoller(
  operationId: string | null | undefined,
  enabled: boolean = true,
  pollIntervalMs: number = 1500,
) {
  useEffect(() => {
    if (!operationId || !enabled) return;
    const api = createAuthenticatedApi();
    if (typeof api.getOperation !== "function") return;

    const existing = activePollers.get(operationId);
    if (existing) {
      existing.refCount += 1;
      existing.fetchFn = (id) => api.getOperation(id);
      return () => {
        existing.refCount -= 1;
        if (existing.refCount <= 0) {
          stopEntry(operationId, existing);
        }
      };
    }

    const entry: PollerEntry = {
      refCount: 1,
      timer: null,
      inFlight: false,
      fetchFn: (id) => api.getOperation(id),
    };
    activePollers.set(operationId, entry);

    const pollOnce = async () => {
      if (entry.inFlight || !activePollers.has(operationId)) return;
      const current = useOperationStore.getState().operations[operationId];
      if (current && isOperationTerminalStatus(current.status)) {
        if (entry.timer !== null) {
          window.clearInterval(entry.timer);
          entry.timer = null;
        }
        return;
      }
      entry.inFlight = true;
      try {
        const detail = await entry.fetchFn(operationId);
        if (detail && activePollers.has(operationId)) {
          useOperationStore.getState().setOperation(detail);
          if (isOperationTerminalStatus(detail.status) && entry.timer !== null) {
            window.clearInterval(entry.timer);
            entry.timer = null;
          }
        }
      } catch {
        // Ignore transient polling failures
      } finally {
        entry.inFlight = false;
      }
    };

    void pollOnce();
    entry.timer = window.setInterval(() => {
      void pollOnce();
    }, pollIntervalMs);

    return () => {
      entry.refCount -= 1;
      if (entry.refCount <= 0) {
        stopEntry(operationId, entry);
      }
    };
  }, [operationId, enabled, pollIntervalMs]);
}

export function resetOperationPollersForTests() {
  for (const [id, entry] of activePollers.entries()) {
    stopEntry(id, entry);
  }
}
