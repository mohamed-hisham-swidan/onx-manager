import { describe, it, expect, beforeEach, vi } from "vitest";
import {
  useAttentionAckStore,
  isAttentionStatus,
  isServerAttentionAcknowledged,
} from "./attentionAckStore";

describe("attentionAckStore", () => {
  beforeEach(() => {
    useAttentionAckStore.getState().clear();
    vi.restoreAllMocks();
  });

  it("recognizes attention statuses", () => {
    expect(isAttentionStatus("crashed")).toBe(true);
    expect(isAttentionStatus("broken")).toBe(true);
    expect(isAttentionStatus("provisioning_failed")).toBe(true);
    expect(isAttentionStatus("running")).toBe(false);
    expect(isAttentionStatus("stopped")).toBe(false);
    expect(isAttentionStatus(undefined)).toBe(false);
  });

  it("acknowledges a crashed server and persists to localStorage", () => {
    useAttentionAckStore.getState().acknowledge("srv-1", "crashed", "2026-11-28T08:00:00Z");

    const record = useAttentionAckStore.getState().acknowledgedByServerId["srv-1"];
    expect(record).toBeDefined();
    expect(record?.status).toBe("crashed");
    expect(record?.updatedAt).toBe("2026-11-28T08:00:00Z");

    expect(
      isServerAttentionAcknowledged(
        { status: "crashed", updated_at: "2026-11-28T08:00:00Z" },
        record,
      ),
    ).toBe(true);
  });

  it("does not consider a newer crash acknowledged", () => {
    useAttentionAckStore.getState().acknowledge("srv-1", "crashed", "2026-11-28T08:00:00Z");
    const record = useAttentionAckStore.getState().acknowledgedByServerId["srv-1"];

    expect(
      isServerAttentionAcknowledged(
        { status: "crashed", updated_at: "2026-11-28T09:00:00Z" },
        record,
      ),
    ).toBe(false);
  });

  it("does not consider a different attention status acknowledged", () => {
    useAttentionAckStore.getState().acknowledge("srv-1", "crashed", "2026-11-28T08:00:00Z");
    const record = useAttentionAckStore.getState().acknowledgedByServerId["srv-1"];

    expect(
      isServerAttentionAcknowledged(
        { status: "broken", updated_at: "2026-11-28T08:00:00Z" },
        record,
      ),
    ).toBe(false);
  });

  it("clears a single server acknowledgment or all acknowledgments", () => {
    useAttentionAckStore.getState().acknowledge("srv-1", "crashed", "2026-11-28T08:00:00Z");
    useAttentionAckStore.getState().acknowledge("srv-2", "broken", "2026-11-28T08:05:00Z");

    useAttentionAckStore.getState().clearServer("srv-1");
    expect(useAttentionAckStore.getState().acknowledgedByServerId["srv-1"]).toBeUndefined();
    expect(useAttentionAckStore.getState().acknowledgedByServerId["srv-2"]).toBeDefined();

    useAttentionAckStore.getState().clear();
    expect(useAttentionAckStore.getState().acknowledgedByServerId).toEqual({});
  });
});
