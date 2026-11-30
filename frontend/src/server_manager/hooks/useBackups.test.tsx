import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useBackupsList, useDeleteBackup } from "./useBackups";

const mockListBackups = vi.fn();
const mockDeleteBackup = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    listBackups: (...args: unknown[]) => mockListBackups(...args),
    deleteBackup: (...args: unknown[]) => mockDeleteBackup(...args),
  }),
}));

describe("useBackupsList adaptive polling", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("polls every 3000ms while any backup is in_progress and stops once terminal", async () => {
    vi.useFakeTimers();
    try {
      mockListBackups
        .mockResolvedValueOnce([{ backup_id: "b1", status: "in_progress" }])
        .mockResolvedValueOnce([{ backup_id: "b1", status: "completed" }]);

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={qc}>{children}</QueryClientProvider>
      );

      renderHook(() => useBackupsList(), { wrapper });

      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
      expect(mockListBackups).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(3100);
      });
      expect(mockListBackups).toHaveBeenCalledTimes(2);

      // Now status is completed -> polling stops
      await act(async () => {
        await vi.advanceTimersByTimeAsync(6500);
      });
      expect(mockListBackups).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("useDeleteBackup", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockDeleteBackup.mockResolvedValue(undefined);
  });

  function createWrapper(qc: QueryClient) {
    return ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
  }

  it("preserves backward compatibility for plain string backup IDs", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useDeleteBackup(), {
      wrapper: createWrapper(qc),
    });

    await act(async () => {
      await result.current.mutateAsync("bkp-legacy");
    });

    expect(mockDeleteBackup).toHaveBeenCalledWith("bkp-legacy");
  });

  it("forwards force and unpinOnly options and invalidates backups, servers, and schedules", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    const { result } = renderHook(() => useDeleteBackup(), {
      wrapper: createWrapper(qc),
    });

    await act(async () => {
      await result.current.mutateAsync({ backupId: "bkp-pinned", force: true });
    });
    expect(mockDeleteBackup).toHaveBeenCalledWith("bkp-pinned", {
      force: true,
      unpinOnly: undefined,
    });

    await act(async () => {
      await result.current.mutateAsync({ backupId: "bkp-stale", unpinOnly: true });
    });
    expect(mockDeleteBackup).toHaveBeenCalledWith("bkp-stale", {
      force: undefined,
      unpinOnly: true,
    });

    const invalidatedKeys = invalidateSpy.mock.calls.map((call) => call[0]?.queryKey);
    expect(invalidatedKeys).toEqual(
      expect.arrayContaining([["backups"], ["servers"], ["schedules"]]),
    );
  });
});
