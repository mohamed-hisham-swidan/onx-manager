import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useServerDetail, useServersList, useServerRuntime, useUpdateServer, useStartServer, useRestartServer } from "./useServers";
import { queryKeys } from "@/services/queryClient";
import { useWSStore } from "@/stores/wsStore";
import { ConnectionState } from "@/websocket/types";

const mockUpdateServer = vi.fn();
const mockListServers = vi.fn();
const mockGetServer = vi.fn();
const mockGetServerRuntime = vi.fn();
const mockStartServer = vi.fn();
const mockRestartServer = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    updateServer: (...args: unknown[]) => mockUpdateServer(...args),
    listServers: (...args: unknown[]) => mockListServers(...args),
    getServer: (...args: unknown[]) => mockGetServer(...args),
    getServerRuntime: (...args: unknown[]) => mockGetServerRuntime(...args),
    startServer: (...args: unknown[]) => mockStartServer(...args),
    restartServer: (...args: unknown[]) => mockRestartServer(...args),
  }),
}));

describe("useUpdateServer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useWSStore.getState().setConnectionState(ConnectionState.DISCONNECTED);
    useWSStore.setState({ channelStates: {} });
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

describe("useStartServer / useRestartServer lastCommit opt-in", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStartServer.mockResolvedValue({ status: "starting" });
    mockRestartServer.mockResolvedValue({ status: "starting" });
  });

  function lifecycleWrapper(qc: QueryClient) {
    return ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
  }

  it("passes lastCommit=true to the API when mutated with { serverId, lastCommit: true }", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const start = renderHook(() => useStartServer(), { wrapper: lifecycleWrapper(qc) });
    await act(async () => {
      await start.result.current.mutateAsync({ serverId: "srv-1", lastCommit: true });
    });
    expect(mockStartServer).toHaveBeenCalledWith("srv-1", true);

    const restart = renderHook(() => useRestartServer(), { wrapper: lifecycleWrapper(qc) });
    await act(async () => {
      await restart.result.current.mutateAsync({ serverId: "srv-1", lastCommit: true });
    });
    expect(mockRestartServer).toHaveBeenCalledWith("srv-1", true);
  });

  it("calls the API without the lastCommit flag for a plain serverId mutation", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const start = renderHook(() => useStartServer(), { wrapper: lifecycleWrapper(qc) });
    await act(async () => {
      await start.result.current.mutateAsync("srv-1");
    });
    expect(mockStartServer).toHaveBeenCalledWith("srv-1");
    expect(mockStartServer).not.toHaveBeenCalledWith("srv-1", true);
  });
});

describe("server list polling while the socket state changes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useWSStore.setState({ channelStates: {}, unattributedRejection: false });
    mockListServers.mockResolvedValue([]);
    mockGetServer.mockResolvedValue({ server_id: "srv-1" });
    mockGetServerRuntime.mockResolvedValue({});
  });

  function pollingWrapper(qc: QueryClient) {
    return ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
  }

  function refetchIntervalOf(qc: QueryClient) {
    const query = qc.getQueryCache().findAll()[0];
    return (query?.options as { refetchInterval?: unknown } | undefined)?.refetchInterval;
  }

  it("does not poll aggressively when connected and resumes polling when disconnected", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    useWSStore.getState().setConnectionState(ConnectionState.CONNECTED);
    const connected = renderHook(() => useServersList(), { wrapper: pollingWrapper(qc) });
    await act(async () => {});
    expect(refetchIntervalOf(qc)).toBe(false);
    connected.unmount();
    qc.clear();

    useWSStore.getState().setConnectionState(ConnectionState.DISCONNECTED);
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useServersList(), { wrapper: pollingWrapper(qc2) });
    await act(async () => {});
    expect(refetchIntervalOf(qc2)).toBe(5000);
  });

  it("backs off detail polling when connected and uses a slow safety cadence for runtime", async () => {
    useWSStore.getState().setConnectionState(ConnectionState.CONNECTED);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useServerDetail("srv-1"), { wrapper: pollingWrapper(qc) });
    await act(async () => {});
    expect(refetchIntervalOf(qc)).toBe(false);
    qc.clear();

    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useServerRuntime("srv-1"), { wrapper: pollingWrapper(qc2) });
    await act(async () => {});
    expect(refetchIntervalOf(qc2)).toBe(60_000);
  });
});
