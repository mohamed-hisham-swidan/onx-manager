import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useUpdateServer } from "./useServers";
import { queryKeys } from "@/services/queryClient";

const mockUpdateServer = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    updateServer: (...args: unknown[]) => mockUpdateServer(...args),
  }),
}));

describe("useUpdateServer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function createWrapper(qc: QueryClient) {
    return ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
  }

  it("synchronously updates list and detail caches on rename", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.servers.list(), [
      { server_id: "srv-1", name: "Old Name" },
      { server_id: "srv-2", name: "Other Server" },
    ]);
    qc.setQueryData(queryKeys.servers.detail("srv-1"), {
      server_id: "srv-1",
      name: "Old Name",
    });
    qc.setQueryData(queryKeys.servers.detail("srv-1", "dev"), {
      server_id: "srv-1",
      name: "Old Name",
    });
    qc.setQueryData([...queryKeys.servers.detail("srv-1"), "runtime"], {
      pid: 123,
    });

    mockUpdateServer.mockResolvedValueOnce({ server_id: "srv-1", name: "New Name" });

    const { result } = renderHook(() => useUpdateServer(), {
      wrapper: createWrapper(qc),
    });

    await act(async () => {
      await result.current.mutateAsync({
        serverId: "srv-1",
        body: { name: "New Name" },
        branch: "dev",
      });
    });

    expect(qc.getQueryData(queryKeys.servers.list())).toEqual([
      { server_id: "srv-1", name: "New Name" },
      { server_id: "srv-2", name: "Other Server" },
    ]);
    expect(qc.getQueryData(queryKeys.servers.detail("srv-1"))).toEqual({
      server_id: "srv-1",
      name: "New Name",
    });
    expect(qc.getQueryData(queryKeys.servers.detail("srv-1", "dev"))).toEqual({
      server_id: "srv-1",
      name: "New Name",
    });
    expect(qc.getQueryData([...queryKeys.servers.detail("srv-1"), "runtime"])).toEqual({
      pid: 123,
    });
  });

  it("falls back to body.name when API response omits name", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.servers.list(), [{ server_id: "srv-1", name: "Old Name" }]);
    qc.setQueryData(queryKeys.servers.detail("srv-1"), {
      server_id: "srv-1",
      name: "Old Name",
    });

    mockUpdateServer.mockResolvedValueOnce({ server_id: "srv-1" });

    const { result } = renderHook(() => useUpdateServer(), {
      wrapper: createWrapper(qc),
    });

    await act(async () => {
      await result.current.mutateAsync({
        serverId: "srv-1",
        body: { name: "Renamed Via Body" },
      });
    });

    expect(qc.getQueryData(queryKeys.servers.list())).toEqual([
      { server_id: "srv-1", name: "Renamed Via Body" },
    ]);
    expect(qc.getQueryData(queryKeys.servers.detail("srv-1"))).toEqual({
      server_id: "srv-1",
      name: "Renamed Via Body",
    });
  });
});
